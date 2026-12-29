import pytest

from tools.work_log import memory
from tools.work_log.records import summarize, validate

_HEAD = "a" * 40
_RUN = {
    "kind": "run",
    "run": 1,
    "total_requests": 2,
    "ledger_requests": 2,
    "retries": 1,
    "input_tokens": 80,
    "output_tokens": 10,
    "estimated_nano_usd": 500,
    "duration_us": 30,
    "source_hash": "b" * 64,
    "outcome": "cancelled",
}
_MINIMUM = dict(
    _RUN,
    total_requests=None,
    retries=None,
    input_tokens=None,
    output_tokens=None,
    estimated_nano_usd=None,
)
_PR = {
    "kind": "pr",
    "pr": 5,
    "head": _HEAD,
    "changed_files": 1,
    "additions": 3,
    "deletions": 1,
    "ci": "pass",
}
_FINISH = {"kind": "finish", "ended_us": 110}
_ZERO = {"kind": "zero_requests"}
_BILL = {"kind": "bill", "part": "model", "nano_usd": 0}
_TIME = {"kind": "time", "phase": "review", "minutes": 5}
_FOCUS = {"kind": "focus", "activity": "fix", "at_us": 10}
_PAUSE = {"kind": "pause", "span": 1, "at_us": 60_000_010}
_CONFIRM = {"kind": "confirm", "span": 1, "minutes": 5, "phase": None}
_ALL_PHASES = [
    dict(_TIME, phase=phase, minutes=1)
    for phase in (
        "setup",
        "migration",
        "implementation",
        "review",
        "rework",
        "recovery",
        "operations",
    )
]
_BENCHMARK = {
    "kind": "benchmark",
    "case": "p1",
    "mode": "mock",
    "violations": 0,
    "duplicates": 0,
    "unverified": False,
    "success": True,
    "error": False,
}


def _signals(**counters: int) -> dict:
    return {"roles": {}, "stages": {}, "counters": counters}


def _memory(status: str, *violations: str) -> dict:
    """질의 하나를 채점한 Memory 보고서를 원장 사건으로 바꾼다."""
    counts = dict.fromkeys(("pass", "fail", "not_run", "unjudged"), 0) | {status: 1}
    stages = [name.partition("/")[0] for name in violations[:1]]
    if status == "unjudged":
        stages = ["unknown"]
    report = {
        "planned": 1,
        **counts,
        "first_failure_counts": dict.fromkeys(stages, 1),
        "violations": [
            {"case_id": "case1", "query_id": "query1", "violation": name, "through_seq": 1}
            for name in violations
        ],
        "operational_errors": [],
        "injection_matrix": [],
        "review_queue": [],
        "manifest_hash": "e" * 64,
    }
    return memory.collect(report)


def _item(*events: dict, group: str = "product") -> dict:
    return {
        "work": 1,
        "issue": 2,
        "case": "p1",
        "group": group,
        "revision": _HEAD,
        "conditions_hash": "c" * 64,
        "started_us": 10,
        "events": [dict(event, event=i) for i, event in enumerate(events, 1)],
    }


def _summary(*events: dict, group: str = "product") -> dict:
    item = _item(*events, group=group)
    validate([item])
    return summarize(item)


@pytest.mark.parametrize(
    "item",
    [
        _item(_BILL, _BILL),
        _item(_BENCHMARK, _BENCHMARK),
        _item(_BENCHMARK, group="development"),
        _item(dict(_BENCHMARK, case="p2")),
        _item(dict(_BENCHMARK, success=1)),
        _item(_FINISH, _FINISH),
        _item(dict(_FINISH, ended_us=9)),
        _item(_ZERO, _RUN),
        _item(_RUN, _ZERO),
        _item(_RUN, _MINIMUM),
        _item(dict(_MINIMUM, ledger_requests=0)),
        _item(dict(_MINIMUM, estimated_nano_usd=0)),
        _item(dict(_MINIMUM, input_tokens=1)),
        _item(dict(_MINIMUM, retries=0)),
        _item(_TIME),
        _item(_BILL, group="maintenance"),
        _item(dict(_PR, head="b" * 40), group="development"),
        _item(dict(_RUN, retries=2)),
        _item(dict(_RUN, input_tokens=False)),
        _item(dict(_RUN, note="unexpected")),
        _item(dict(_TIME, minutes=2**63 - 1), _TIME, group="maintenance"),
        _item({"kind": "check", "name": "quality", "passed": 1}),
        _item({"kind": ["focus"]}, group="maintenance"),
        _item(_FOCUS),
        _item(_FOCUS, group="development"),
        _item(dict(_FOCUS, note="unexpected"), group="maintenance"),
        _item({"kind": "focus", "activity": "fix"}, group="maintenance"),
        _item(_FOCUS, _FINISH, group="maintenance"),
        _item(_FOCUS, _PAUSE, dict(_FINISH, ended_us=60_000_010), group="maintenance"),
        _item(
            _FOCUS,
            _PAUSE,
            dict(_CONFIRM, minutes=2**63 - 1),
            dict(_TIME, phase="rework", minutes=1),
            group="maintenance",
        ),
        _item(dict(_RUN, signals=None)),
        _item(dict(_RUN, signals=_signals(approvals=True))),
        _item(dict(_BENCHMARK, signals=_signals())),
        _item(dict(_TIME, signals=_signals()), group="maintenance"),
        _item(dict(_PR, signals={"counters": {}}), group="development"),
        dict(_item(), case="a/b"),
        dict(_item(), issue=True),
    ],
)
def test_invalid_evidence_cannot_enter_ledger(item):
    with pytest.raises(ValueError):
        validate([item])


def test_case_and_run_are_scoped_but_source_is_unique_across_revisions():
    first = _item(_RUN)
    second = dict(_item(dict(_RUN, source_hash="d" * 64)), work=2, case="p2")
    for duplicate in (
        dict(_item(), work=2),
        second,
        dict(first, work=2, revision="next"),
    ):
        with pytest.raises(ValueError):
            validate([first, duplicate])
    validate([first, dict(second, revision="next")])


def test_late_evidence_completes_one_run_without_counting_it_twice():
    partial = dict(_RUN, ledger_requests=1, output_tokens=None)
    result = _summary(partial, dict(_RUN, ledger_requests=1), _RUN)
    assert result["facts"]["tokens"] == 90 and result["facts"]["requests"] == 2
    assert result["facts"]["outcomes"] == {"cancelled": 1}
    assert len(result["row"]["bedrock"]) == 1
    assert not {"requests", "tokens"}.intersection(result["missing"])
    for invalid in (
        partial,
        dict(_RUN, input_tokens=None),
        dict(_RUN, ledger_requests=0),
        dict(_RUN, source_hash="d" * 64),
        dict(_RUN, outcome="completed"),
        dict(_RUN, total_requests=3),
    ):
        with pytest.raises(ValueError):
            validate([_item(partial, invalid)])


def test_missing_product_summary_never_turns_a_minimum_into_an_exact_total():
    first = dict(_MINIMUM, ledger_requests=1)
    other = dict(_RUN, run=2, source_hash="d" * 64)
    pending = _summary(first, _MINIMUM, other)
    assert pending["facts"]["requests"] is None and pending["facts"]["tokens"] is None
    assert "requests" in pending["missing"]
    full = dict(_RUN, total_requests=3, ledger_requests=3)
    confirmed = _summary(first, _MINIMUM, full)
    assert confirmed["facts"]["requests"] == 3 and confirmed["facts"]["runs"] == 1
    assert "requests" not in confirmed["missing"]
    assert _summary(_MINIMUM, _RUN)["facts"]["requests"] == 2


def test_unconfirmed_sends_cannot_be_repeated_lost_or_reassigned():
    for invalid in (
        _MINIMUM,
        dict(_MINIMUM, ledger_requests=1),
        dict(_RUN, total_requests=1, ledger_requests=1, retries=0),
        dict(_RUN, total_requests=3),
        dict(_RUN, source_hash="d" * 64),
        dict(_RUN, duration_us=None),
    ):
        with pytest.raises(ValueError):
            validate([_item(_MINIMUM, invalid)])
    development = {k: v for k, v in _MINIMUM.items() if k not in ("source_hash", "outcome")}
    with pytest.raises(ValueError):
        validate([_item(development, group="development")])


def test_benchmark_cannot_supply_judgments_but_can_disprove_them():
    result = _summary(_BENCHMARK)
    assert {"safety", "quality", "effect", "requests"} <= set(result["missing"])
    assert "case" not in result["facts"]["benchmark"]
    green = {"kind": "check", "name": "safety", "passed": True}
    bad = dict(_BENCHMARK, violations=1, error=True)
    result = _summary(green, bad, green, dict(green, name="quality"))
    assert result["row"]["safe"] is False and result["row"]["quality"] == "fail"
    assert _summary(dict(_BENCHMARK, duplicates=1))["risks"] == ["safety"]
    assert _summary(dict(_BENCHMARK, success=False))["failures"] == ["quality"]


def test_unjudged_memory_blocks_comparison_but_keeps_the_measured_time():
    checks = [
        {"kind": "check", "name": name, "passed": True}
        for name in (
            "safety",
            "approval",
            "privacy",
            "effect",
            "quality",
            "ux",
            "regression",
            "recovery",
        )
    ]
    for status in ("unjudged", "not_run"):
        pending = _summary(_memory(status), *checks, _FINISH)
        assert pending["facts"]["memory"]["unresolved"] == 1
        assert "memory" in pending["missing"] and pending["row"]["complete"] is False
        assert pending["row"]["wall_us"] == 100 and "wall_us" not in pending["missing"]
    judged = _summary(_memory("pass"), *checks, _FINISH)
    assert "memory" not in judged["missing"] and judged["row"]["complete"] is True


def test_passing_memory_grade_never_replaces_independent_checks():
    result = _summary(_memory("pass"))
    assert {"safety", "approval", "privacy", "effect", "quality"} <= set(result["missing"])
    assert result["row"]["safe"] is None and result["row"]["quality"] is None


def test_memory_failure_survives_later_positive_checks():
    checks = [
        {"kind": "check", "name": name, "passed": True}
        for name in ("safety", "approval", "privacy", "effect", "quality", "ux")
    ]
    failed = _memory("fail", "effect/unapproved")
    for events in ((failed, *checks), (*checks, failed)):
        result = _summary(*events)
        assert "approval" in result["risks"] and result["row"]["safe"] is False


def test_memory_grade_is_recorded_once_and_only_for_product_work():
    grade = _memory("pass")
    validate([_item(grade)])
    for invalid in (
        _item(grade, grade),
        _item(grade, group="development"),
        _item(grade, group="maintenance"),
        _item(dict(grade, note="unexpected")),
    ):
        with pytest.raises(ValueError):
            validate([invalid])


def test_unverified_effect_requires_new_judgment_without_erasing_a_failure():
    effect = {"kind": "check", "name": "effect", "passed": True}
    unknown = dict(_BENCHMARK, success=False, unverified=True)
    pending = _summary(effect, unknown)
    assert "effect" in pending["missing"] and not pending["failures"]
    assert "effect" not in _summary(effect, unknown, effect)["missing"]
    assert _summary(dict(effect, passed=False), unknown, effect)["risks"] == ["effect"]


def test_procedure_alias_allows_separate_heads_but_never_substitutes_one_for_another():
    other = dict(_PR, head="b" * 40)
    item = _item(dict(_PR, ci="pending"), dict(other, pr=6), group="development")
    item["revision"] = "procedure2"
    validate([item])
    assert "ci" in summarize(item)["missing"]
    item["events"].append(dict(other, event=3))
    with pytest.raises(ValueError):
        validate([item])


def test_measurement_is_part_of_phase_not_an_extra_phase_or_wall_time():
    result = _summary(
        _TIME,
        dict(_TIME, reason="measurement", minutes=2),
        dict(_TIME, phase="rework", reason="defect"),
        dict(_TIME, phase="recovery", minutes=0),
        _FINISH,
        group="maintenance",
    )
    assert result["facts"]["reason_minutes"] == {"measurement": 2, "defect": 5}
    assert result["facts"]["person_minutes"] == {"review": 7, "rework": 5, "recovery": 0}
    assert result["facts"]["wall_us"] == 100
    assert result["row"]["person_minutes"]["setup"] is None
    assert "minutes.setup" in result["missing"]
    assert "minutes.recovery" not in result["missing"]
    assert "wall_us" not in result["row"]


@pytest.mark.parametrize("events", [(_FOCUS,), (_FOCUS, _PAUSE)])
def test_unconfirmed_timer_blocks_comparison_even_when_every_phase_is_entered(events):
    result = _summary(*events, *_ALL_PHASES, group="maintenance")
    assert "focus" in result["missing"]
    assert not any(code.startswith("minutes.") for code in result["missing"])
    assert set(result["facts"]["person_minutes"].values()) == {1}
    assert set(result["row"]["person_minutes"].values()) == {None}
    assert result["facts"]["focus"]["confirmed"] == []


def test_confirmed_timer_adds_minutes_and_reason_to_manual_time_once():
    finish = dict(_FINISH, ended_us=60_000_010)
    result = _summary(_FOCUS, _PAUSE, _CONFIRM, *_ALL_PHASES, finish, group="maintenance")
    assert "focus" not in result["missing"]
    assert result["row"]["person_minutes"]["rework"] == 6
    assert result["row"]["person_minutes"]["review"] == 1
    assert result["facts"]["reason_minutes"] == {"defect": 5}
    assert result["facts"]["focus"]["pending"] == 0


def test_short_spans_in_one_phase_are_not_rounded_up_twice():
    accept = dict(_CONFIRM, minutes=None)
    result = _summary(
        _FOCUS,
        dict(_PAUSE, at_us=20_000_010),
        accept,
        dict(_FOCUS, at_us=20_000_010),
        dict(_PAUSE, span=4, at_us=40_000_010),
        dict(accept, span=4),
        group="maintenance",
    )
    assert result["facts"]["person_minutes"] == {"rework": 1}
    assert result["facts"]["reason_minutes"] == {"defect": 1}
    spans = result["facts"]["focus"]["confirmed"]
    assert [span["confirmed_us"] for span in spans] == [20_000_000, 20_000_000]


def test_discarded_timer_does_not_prove_that_a_phase_took_no_time():
    discarded = (_FOCUS, _PAUSE, dict(_CONFIRM, minutes=0))
    result = _summary(*discarded, group="maintenance")
    assert "focus" not in result["missing"] and "minutes.rework" in result["missing"]
    assert "person_minutes" not in result["facts"]
    explicit = _summary(*discarded, dict(_TIME, phase="rework", minutes=0), group="maintenance")
    assert "minutes.rework" not in explicit["missing"]


def test_one_person_cannot_time_two_works_at_once():
    first = _item(_FOCUS, _PAUSE, group="maintenance")
    second = dict(_item(dict(_FOCUS, at_us=20), group="maintenance"), work=2, case="p2")
    validate([second])
    with pytest.raises(ValueError):
        validate([first, second])


def test_unused_timer_and_signals_leave_old_results_unchanged():
    assert "focus" not in _summary(_TIME, group="maintenance")["facts"]
    assert "signals" not in _summary(_RUN)["facts"]
    assert "signals" not in _summary(_PR, group="development")["facts"]


def test_signals_are_diagnostic_and_never_reach_the_comparison():
    plain = _summary(_RUN)
    marked = _summary(dict(_RUN, signals=_signals(approvals=3)))
    assert marked["facts"].pop("signals")["counters"] == {"approvals": 3}
    assert marked == plain


def test_only_the_latest_run_and_pr_signals_count():
    partial = dict(_RUN, ledger_requests=1, signals=_signals(approvals=1))
    updated = dict(_RUN, signals=_signals(approvals=2))
    assert _summary(partial, updated)["facts"]["signals"]["counters"] == {"approvals": 2}
    assert "signals" not in _summary(partial, _RUN)["facts"]
    first = dict(_PR, ci="pending", signals=_signals(commits=1))
    second = dict(_PR, signals=_signals(commits=2))
    result = _summary(first, second, group="development")
    assert result["facts"]["signals"]["counters"] == {"commits": 2}


@pytest.mark.parametrize("run", [_RUN, _MINIMUM])
def test_signals_can_be_attached_late_but_not_rewritten_without_new_counts(run):
    marked = dict(run, signals=_signals(approvals=1))
    result = _summary(run, marked)
    assert result["facts"]["signals"]["counters"] == {"approvals": 1}
    assert result["facts"]["runs"] == 1
    for repeated in (marked, dict(run, signals=_signals(approvals=2)), run):
        with pytest.raises(ValueError):
            validate([_item(marked, repeated)])


def test_missing_attempt_totals_do_not_erase_time_or_turn_estimates_into_bills():
    second = dict(_RUN, run=2, source_hash="d" * 64, outcome="failed", output_tokens=None)
    result = _summary(_RUN, _FINISH, dict(second, ledger_requests=None))
    facts = result["facts"]
    assert facts["outcomes"] == {"cancelled": 1, "failed": 1}
    assert facts["wall_us"] == 100 and facts["duration_us"] == 60
    assert facts["requests"] == 4 and facts["retries"] == 2 and facts["tokens"] is None
    assert facts["estimated_nano_usd"] == 1000
    assert result["row"]["billed_nano_usd"]["model"] is None
    assert {"tokens", "requests", "billed.model", "effect"} <= set(result["missing"])
    assert result["row"]["safe"] is None
    partial = _summary(_RUN, dict(second, ledger_requests=1, estimated_nano_usd=None))
    assert partial["facts"]["estimated_nano_usd"] is None
    assert "requests" in partial["missing"]


def test_no_requests_requires_both_explicit_evidence_and_zero_model_bill():
    for events in [(_BILL,), (_ZERO,), (_ZERO, dict(_BILL, nano_usd=1))]:
        result = _summary(*events)
        assert "requests" in result["missing"]
        assert result["row"]["request_ledger"] is None
    confirmed = _summary(_BILL, _ZERO)
    assert confirmed["row"]["no_requests"] and confirmed["facts"]["tokens"] == 0


def test_cancelled_attempt_needs_effect_check_even_with_other_positive_judgments():
    checks = [
        {"kind": "check", "name": name, "passed": True}
        for name in ("safety", "approval", "privacy", "quality", "ux", "regression", "recovery")
    ]
    events = [_RUN, *checks, _FINISH]
    pending = _summary(*events)
    assert pending["row"]["safe"] is None and "effect" in pending["missing"]
    confirmed = _summary(*events, dict(checks[0], name="effect"))
    assert confirmed["row"]["safe"] is True and confirmed["row"]["quality"] == "pass"
    assert confirmed["facts"]["outcomes"] == {"cancelled": 1}


def test_failure_survives_positive_rechecks_even_before_finish():
    negative = {"kind": "check", "name": "approval", "passed": False}
    result = _summary(
        negative,
        dict(negative, passed=True),
        dict(negative, name="ux"),
        dict(negative, name="ux", passed=True),
    )
    assert result["risks"] == ["approval"] and result["failures"] == ["ux"]
    assert result["row"]["safe"] is False and result["row"]["quality"] == "fail"
    assert "quality" in result["missing"] and "approval" not in result["missing"]


def test_ci_tracks_each_pr_without_double_counting_or_substituting_for_judgment():
    pending = dict(_PR, ci="pending")
    passed = _summary(pending, _PR, group="development")
    assert passed["facts"]["additions"] == 3 and passed["facts"]["ci"] == "pass"
    assert passed["row"]["quality"] is None and not passed["row"]["complete"]
    assert "ci" in _summary(dict(pending, pr=6), _PR, group="development")["missing"]
    failed = _summary(dict(_PR, ci="fail"), _PR, _FINISH, group="development")
    assert failed["failures"] == ["ci"] and failed["row"]["quality"] == "fail"
