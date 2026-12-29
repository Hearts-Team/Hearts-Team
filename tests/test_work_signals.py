import pytest

from tools.work_log import signals

SECRET = "synthetic-private-field"
_ROLE = {
    "requests": 2,
    "retries": 1,
    "input_tokens": 20,
    "output_tokens": 3,
    "cache_read_tokens": 5,
    "cache_write_tokens": 0,
    "wait_us": None,
    "sdk_us": 10,
}
_STAGE = {"count": 2, "failed": 1, "duration_us": 30}
_EMPTY = {"roles": {}, "stages": {}, "counters": {}}


def _run(number, **data):
    return {"kind": "run", "run": number, "signals": {**_EMPTY, **data}}


def _pr(number, ci, **counts):
    return {"kind": "pr", "pr": number, "ci": ci, "signals": dict(_EMPTY, counters=counts)}


def _item(*events, work=1):
    return {"work": work, "events": [dict(e, event=n) for n, e in enumerate(events, 1)]}


@pytest.mark.parametrize(
    ("group", "event"),
    [
        ("product", _pr(1, "pass")),
        ("maintenance", _run(1)),
        ("development", dict(_run(1), kind="bill")),
        ("development", _run(1, roles={"answer": _ROLE})),
        ("development", _run(1, counters={"commits": 1})),
        ("product", _run(1, roles={"child": _ROLE})),
        ("product", _run(1, stages={"ci": _STAGE})),
        ("product", _run(1, counters={"review_changes": 1})),
        ("product", _run(1, counters={"response_us": 1})),
        ("development", _pr(1, "pass", memory_reads=1)),
        ("development", _pr(1, "pass", first_pass=2, observed_prs=1)),
        ("development", _pr(1, "pending", first_pass=1, observed_prs=1)),
        ("development", _pr(1, "pass", first_pass=1, observed_prs=1, reruns=1)),
        ("product", _run(1, note=SECRET)),
        ("product", dict(_run(1), signals={"roles": {}})),
        ("product", _run(1, counters={SECRET: 1})),
        ("product", _run(1, roles={SECRET: _ROLE})),
        ("product", _run(1, stages={SECRET: _STAGE})),
        ("product", _run(1, roles=[])),
        ("product", _run(1, roles={"other": None})),
        ("product", _run(1, roles={"other": {"requests": 1}})),
        ("product", _run(1, roles={"other": dict(_ROLE, retries=3)})),
        ("product", _run(1, roles={"agent": dict(_ROLE, requests=None)})),
        ("product", _run(1, roles={"agent": dict(_ROLE, user=SECRET)})),
        ("product", _run(1, stages={"llm": dict(_STAGE, failed=3)})),
        ("product", _run(1, stages={"llm": dict(_STAGE, failed=None)})),
        ("product", _run(1, stages={"tool": dict(_STAGE, error=SECRET)})),
        ("product", _run(1, counters={"approvals": None})),
    ],
)
def test_signals_reject_private_unrelated_or_inconsistent_evidence(group, event):
    with pytest.raises(ValueError) as error:
        signals.validate(group, event)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("bad", [True, -1, 0.0, 2**63, SECRET, []])
def test_numeric_fields_do_not_accept_labels_booleans_or_out_of_range_values(bad):
    for key in _ROLE:
        with pytest.raises(ValueError):
            signals.validate("product", _run(1, roles={"other": {**_ROLE, key: bad}}))
    for key in _STAGE:
        with pytest.raises(ValueError):
            signals.validate("product", _run(1, stages={"llm": {**_STAGE, key: bad}}))
    with pytest.raises(ValueError):
        signals.validate("product", _run(1, counters={"recovery_us": bad}))


def test_only_latest_snapshot_counts_and_missing_durations_stay_unknown():
    early = _run(1, roles={"other": _ROLE}, counters={"approvals": 2})
    current = _run(1, roles={"agent": _ROLE}, stages={"llm": _STAGE}, counters={"questions": 2})
    other = _run(
        2,
        roles={"agent": dict(_ROLE, sdk_us=None, wait_us=15, retries=None)},
        stages={"llm": dict(_STAGE, duration_us=None)},
        counters={"questions": 1, "rejections": 0},
    )
    for event in (early, current, other):
        signals.validate("product", event)
    assert signals.summarize(_item(early, other, current)) == {
        "roles": {
            "agent": dict(
                _ROLE,
                requests=4,
                retries=None,
                input_tokens=40,
                output_tokens=6,
                cache_read_tokens=10,
                sdk_us=None,
            )
        },
        "stages": {"llm": {"count": 4, "failed": 2, "duration_us": None}},
        "counters": {"questions": 3, "rejections": 0},
    }
    assert signals.summarize(_item(early, {"kind": "run", "run": 1})) == {}
    late = {"kind": "pr", "pr": 1, "ci": "pass"}
    assert signals.summarize(_item(_pr(1, "pass", commits=1), late)) == {}


def test_observations_keep_latest_id_but_do_not_erase_an_earlier_ci_failure():
    item = _item(
        _pr(3, "fail", review_changes=1, commits=2),
        _pr(4, "pending"),
        _run(3),
        _pr(3, "pass", commits=3, observed_prs=1, first_pass=1),
        _pr(4, "pending", review_changes=2),
        _pr(5, "pending"),
        _pr(6, "pass"),
        _run(3),
    )
    runs, prs, failed = signals.latest(item["events"])
    assert {n: e["event"] for n, e in runs.items()} == {3: 8}
    assert {n: e["event"] for n, e in prs.items()} == {3: 4, 4: 5, 5: 6, 6: 7}
    assert failed == {3}
    assert signals.summarize(item)["counters"] == {
        "commits": 3,
        "observed_prs": 1,
        "first_pass": 0,
        "review_changes": 2,
    }
    rows = signals.observations([item])
    assert [(r["event"], r["activity"]) for r in rows] == [
        (4, "ci_failed"),
        (5, "changes_requested"),
        (6, "ci_pending"),
        (7, "ci_passed"),
        (8, "model"),
    ]
    assert rows[0]["category"] == "verification"


@pytest.mark.parametrize(
    ("phase", "reason", "activity", "category"),
    [
        ("rework", "review", "fix", "rework"),
        ("rework", "design", "fix", "rework"),
        ("recovery", "defect", "restore", "recovery"),
        ("implementation", "design", "design", "feature"),
        ("operations", "measurement", "measure", "measurement"),
    ],
)
def test_phase_takes_precedence_over_unrelated_reasons_except_measurement(
    phase, reason, activity, category
):
    item = _item({"kind": "time", "phase": phase, "reason": reason, "minutes": 2})
    [row] = signals.observations([item])
    assert (row["activity"], row["category"]) == (activity, category)


def test_manual_increments_and_interventions_remain_distinct_from_timer_updates():
    review = {"kind": "time", "phase": "review", "minutes": 1}
    check = {"kind": "check", "name": "approval", "passed": False}
    item = _item(
        {"kind": "focus", "activity": "other", "at_us": 1},
        {"kind": "pause", "span": 1, "at_us": 2},
        {"kind": "confirm", "span": 1, "phase": "review", "minutes": 1},
        review,
        review,
        dict(review, reason="measurement"),
        dict(review, phase="rework"),
        dict(review, phase="recovery"),
        check,
        dict(check, passed=True),
    )
    product = _item(
        dict(_run(1), outcome="cancelled"), {"kind": "benchmark"}, {"kind": "memory"}, work=2
    )
    rows = signals.observations([item, product])
    assert rows[0] == {"work": 1, "event": 1, "activity": "other", "category": "unknown"}
    assert [(r["work"], r["event"], r["activity"]) for r in rows[1:]] == [
        (1, 4, "review"),
        (1, 5, "review"),
        (1, 6, "measure"),
        (1, 7, "fix"),
        (1, 8, "restore"),
        (1, 9, "check"),
        (1, 10, "check"),
        (2, 1, "interrupted"),
        (2, 2, "test"),
        (2, 3, "test"),
    ]
    duplicate = {"kind": "focus", "activity": "duplicate", "at_us": 1}
    run = _run(1, counters={"duplicate_logs": 2})
    manual, automatic = signals.observations([_item(duplicate), _item(run, work=2)])
    assert manual["category"] == "waste" and automatic["category"] != "waste"
    assert signals.classify("retry") == signals.classify("interrupted") == "unknown"
    with pytest.raises(ValueError):
        signals.classify(SECRET)
