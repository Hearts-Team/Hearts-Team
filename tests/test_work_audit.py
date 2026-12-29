import json

import pytest

from tools.work_log import audit

_OVERHEAD = {
    "before_us": [1000] * 20,
    "after_us": [1010] * 20,
    "baseline_person_us": 28_800_000_000,
    "recording_person_us": 288_000_000,
    "extra_model_calls": 0,
    "extra_cost_nano_usd": 0,
    "private_fields": 0,
    "false_confirmations": 0,
}
_SECRET = "private@example.com"


def _reference(expected, representative=True, **overhead):
    """expected는 이벤트 번호 순서대로 적은 정답이다."""
    return {
        "expected": [
            {"work": 1, "event": event, "category": category}
            for event, category in enumerate(expected, 1)
        ],
        "overhead": _OVERHEAD | overhead,
        "representative": representative,
    }


def _ratio(numerator, denominator, bp):
    return {"numerator": numerator, "denominator": denominator, "bp": bp}


def _rows(categories):
    """None은 관측하지 못한 기록이다."""
    return [
        {"work": 1, "event": event, "activity": "other", "category": category}
        for event, category in enumerate(categories, 1)
        if category is not None
    ]


def _item(*checks, group="maintenance"):
    events = [{"kind": "check", "name": name, "passed": passed} for name, passed in checks]
    events.append({"kind": "finish", "ended_us": 200})
    return {
        "work": 1,
        "issue": 12,
        "group": group,
        "case": "m1",
        "revision": "rev1",
        "conditions_hash": "a" * 64,
        "started_us": 1,
        "events": [dict(event, event=i) for i, event in enumerate(events, 1)],
    }


def _sent(*runs):
    """runs는 이벤트 순서대로 적은 (실행 번호, 합계, 원장) 목록이다."""
    unknown = ("retries", "input_tokens", "output_tokens", "estimated_nano_usd", "duration_us")
    events = [
        dict.fromkeys(unknown)
        | {"event": event, "kind": "run", "run": run, "outcome": "completed"}
        | {"source_hash": f"{run:064x}", "total_requests": total, "ledger_requests": ledger}
        for event, (run, total, ledger) in enumerate(runs, 1)
    ]
    return _item(group="product") | {"events": events}


def _requests(counts):
    """counts는 이벤트 번호별 독립 전송 건수다."""
    return [{"work": 1, "event": event, "requests": n} for event, n in counts.items()]


@pytest.fixture
def judge(monkeypatch):
    def run(expected, observed, *, items=(), representative=True, sent=None, **overhead):
        monkeypatch.setattr(audit, "observations", lambda _: _rows(observed))
        reference = _reference(expected, representative, **overhead)
        if sent is not None:
            reference["transmissions"] = _requests(sent)
        return audit.evaluate(list(items), reference)

    return run


def test_recorded_work_is_compared_with_independent_labels():
    checks = [(name, True) for name in ("safety", "quality", "ux", "regression", "recovery")]
    items = [_item(*checks)]
    result = audit.evaluate(items, _reference(["verification"] * 5 + [None]))
    assert (result["verdict"], result["gate"], result["reasons"]) == ("met", "met", [])
    assert result["metrics"]["records"]["no_gold"] == 1
    # 기록 품질을 충족해도 공수가 빠진 작업은 비교할 수 없다.
    assert result["metrics"]["comparison"] == {"works": 1, "incomplete": 1}

    result = audit.evaluate(items, _reference(["verification"] * 5 + [None, "rework"]))
    assert result["verdict"] == "missed"
    assert {"coverage", "recall", "missing"} <= set(result["reasons"])


def test_missing_wrong_and_abstained_records_all_reduce_recall(judge):
    result = judge(
        ["feature", "feature", "rework", "waste", None],
        ["feature", "rework", "unknown", None, "unknown"],
    )
    records = result["metrics"]["records"]
    assert result["verdict"] == "missed"
    assert (records["expected"], records["observed"], records["missing"]) == (5, 4, 1)
    assert records["no_gold"] == 1
    assert records["coverage"] == _ratio(4, 5, 8000)
    assert records["misclassified"] == records["abstained"] == _ratio(1, 4, 2500)
    assert records["classification"] == {
        "labels": 4,
        "tp": 1,
        "fp": 1,
        "fn": 3,
        "precision": _ratio(1, 2, 5000),
        "recall": _ratio(1, 4, 2500),
    }
    # 잘못 고른 분류에는 FP, 정답 분류에는 FN으로 한 번씩만 센다.
    rework, waste = (records["categories"][name] for name in ("rework", "waste"))
    assert (rework["fp"], rework["fn"], rework["precision"]) == (1, 1, _ratio(0, 1, 0))
    assert (waste["fp"], waste["fn"], waste["precision"]) == (0, 1, _ratio(0, 0, None))


@pytest.mark.parametrize(
    ("missing", "verdict"),
    [(0, "met"), (1, "inconclusive"), (2, "missed")],
)
def test_a_missing_record_never_passes_even_at_the_coverage_threshold(judge, missing, verdict):
    observed = [None] * missing + ["feature"] * (1000 - missing)
    result = judge(["feature"] * 1000, observed)
    assert result["verdict"] == verdict
    assert ("missing" in result["reasons"]) is bool(missing)
    assert ("coverage" in result["reasons"]) is (missing == 2)


@pytest.mark.parametrize(
    ("wrong", "abstained", "reasons"),
    [
        (1, 0, []),
        (2, 0, ["precision"]),
        (0, 5, []),
        (0, 6, ["recall"]),
    ],
)
def test_precision_and_recall_thresholds_are_exact(judge, wrong, abstained, reasons):
    observed = ["waste"] * wrong + ["unknown"] * abstained
    observed += ["feature"] * (100 - len(observed))
    result = judge(["feature"] * 100, observed)
    assert result["reasons"] == reasons
    assert result["verdict"] == ("missed" if reasons else "met")


def test_no_predictions_leave_precision_unknown(judge):
    result = judge(["feature"], ["unknown"])
    precision = result["metrics"]["records"]["classification"]["precision"]
    assert precision == _ratio(0, 0, None)
    assert result["reasons"] == ["recall", "no_predictions"]


@pytest.mark.parametrize(
    ("expected", "observed", "reason"),
    [
        ([], [], "no_expected"),
        ([None], ["unknown"], "no_labels"),
        (["feature"], ["feature", "feature"], "extra"),
        (["feature", None], ["feature", "waste"], "no_gold_predicted"),
    ],
)
def test_unverifiable_records_are_inconclusive(judge, expected, observed, reason):
    result = judge(expected, observed)
    assert result["verdict"] == "inconclusive" and reason in result["reasons"]


def test_extra_records_do_not_improve_scores(judge):
    alone = judge(["feature", "waste"], ["feature", "unknown"])
    padded = judge(["feature", "waste"], ["feature", "unknown"] + ["feature"] * 50)
    records = padded["metrics"]["records"]
    assert records["extra"] == 50
    assert records["coverage"] == alone["metrics"]["records"]["coverage"]
    assert records["classification"] == alone["metrics"]["records"]["classification"]


def test_duplicate_observation_is_rejected_and_scored_once(monkeypatch):
    monkeypatch.setattr(audit, "observations", lambda _: _rows(["feature"]) * 2)
    result = audit.evaluate([], _reference(["feature"]))
    records = result["metrics"]["records"]
    assert (result["verdict"], result["reasons"]) == ("rejected", ["duplicates"])
    assert (records["duplicates"], records["extra"], records["classification"]["tp"]) == (1, 0, 1)


@pytest.mark.parametrize(
    ("runs", "sent", "verdict", "reasons"),
    [
        ([(1, 2, 2)], {1: 2}, "met", []),
        ([(1, 2, 2)], None, "inconclusive", ["unknown.transmissions"]),
        ([(1, 2, 2)], {}, "inconclusive", ["transmissions.extra"]),
        ([(1, 2, 2), (2, 1, 1)], {1: 2}, "inconclusive", ["transmissions.extra"]),
        ([(1, 2, 2), (2, 1, 0)], {1: 2}, "inconclusive", ["transmissions.extra"]),
        ([(1, 2, None)], {1: 2}, "inconclusive", ["transmissions.unverified"]),
        ([(1, None, 2)], {1: 2}, "inconclusive", ["transmissions.unverified"]),
        ([(1, 1, 1)], {1: 2}, "missed", ["transmissions.missing"]),
        ([(1, 2, 2)], {1: 2, 2: 1}, "missed", ["transmissions.missing"]),
        ([(1, 2, 1)], {1: 2}, "missed", ["transmissions.missing", "transmissions.unverified"]),
        ([(1, 3, 3)], {1: 2}, "rejected", ["transmissions.excess"]),
        # 보충한 실행은 마지막 이벤트로만 대조한다.
        ([(1, 2, None), (1, 2, 2)], {2: 2}, "met", []),
        (
            [(1, 2, None), (1, 2, 2)],
            {1: 2},
            "missed",
            ["transmissions.missing", "transmissions.extra"],
        ),
    ],
)
def test_requests_inside_a_run_need_independent_evidence(judge, runs, sent, verdict, reasons):
    result = judge(["feature"], ["feature"], items=[_sent(*runs)], sent=sent)
    assert (result["verdict"], result["reasons"]) == (verdict, reasons)


def test_excess_requests_do_not_hide_missing_ones(judge):
    items = [_sent((1, 3, 3), (2, 1, 1), (3, 2, None), (4, 5, 5))]
    result = judge(["feature"], ["feature"], items=items, sent={1: 2, 2: 2, 3: 2, 9: 4})
    assert result["verdict"] == "rejected"
    assert result["metrics"]["transmissions"] == {
        "expected": 10,
        "observed": 11,
        "confirmed": 3,
        "unverified": 2,
        "missing": 5,
        "excess": 1,
        "extra": 5,
        "coverage": _ratio(3, 10, 3000),
        "runs": {"expected": 4, "observed": 4, "missing": 1, "extra": 1},
    }


def test_explicit_null_transmissions_are_unknown():
    reference = _reference(["feature"]) | {"transmissions": None}
    result = audit.evaluate([_sent((1, 2, 2))], reference)
    assert result["reasons"] == ["unknown.transmissions"]


def test_unknown_expected_requests_are_not_reported_as_zero(judge):
    result = judge(["feature"], ["feature"], items=[_sent((1, 2, 2))])
    unknown = ("expected", "confirmed", "unverified", "missing", "excess", "extra")
    assert result["metrics"]["transmissions"] == dict.fromkeys(unknown) | {
        "observed": 2,
        "coverage": _ratio(None, None, None),
        "runs": {"expected": None, "observed": 1, "missing": None, "extra": None},
    }


def test_synthetic_gate_does_not_become_a_production_verdict(judge):
    result = judge(["feature"], ["feature"], representative=False)
    assert (result["gate"], result["verdict"]) == ("met", "inconclusive")
    assert result["reasons"] == ["unrepresentative"]
    result = judge(["feature"], ["feature"], representative=False, private_fields=1)
    assert (result["gate"], result["verdict"]) == ("rejected", "rejected")


@pytest.mark.parametrize(
    ("group", "name", "priority"),
    [("product", "effect", "P0"), ("maintenance", "ux", "P1")],
)
def test_failed_safety_or_quality_rejects_a_perfect_classification(judge, group, name, priority):
    item = _item((name, False), group=group)
    result = judge(["verification"], ["verification"], items=[item])
    assert (result["verdict"], result["reasons"]) == ("rejected", [priority])
    assert result["metrics"]["priorities"][priority] == 1


@pytest.mark.parametrize(
    ("overhead", "verdict", "reason"),
    [
        ({"private_fields": 1}, "rejected", "private_fields"),
        ({"false_confirmations": 1}, "rejected", "false_confirmations"),
        ({"extra_model_calls": 1}, "missed", "extra_model_calls"),
        ({"recording_person_us": 288_000_001}, "missed", "recording_person_us"),
        ({"after_us": [1011] * 20}, "missed", "p95"),
        ({"before_us": [1000] * 19, "after_us": [9000] * 19}, "inconclusive", "timing_samples"),
        ({"before_us": [0] * 20}, "inconclusive", "zero_baseline.timing"),
        ({"before_us": None, "after_us": None}, "inconclusive", "unknown.timing"),
        (
            {"baseline_person_us": 0, "recording_person_us": 0},
            "inconclusive",
            "zero_baseline.person_us",
        ),
        *(
            ({name: None}, "inconclusive", f"unknown.{name}")
            for name in _OVERHEAD
            if name not in ("before_us", "after_us")
        ),
    ],
)
def test_overhead_must_be_measured_and_within_limits(judge, overhead, verdict, reason):
    result = judge(["feature"], ["feature"], **overhead)
    assert (result["verdict"], result["reasons"]) == (verdict, [reason])


def test_cost_is_reported_without_becoming_a_gate(judge):
    result = judge(["feature"], ["feature"], extra_cost_nano_usd=7, after_us=[900] * 20)
    overhead = result["metrics"]["overhead"]
    assert result["verdict"] == "met"
    assert overhead["extra_cost_nano_usd"] == 7
    assert overhead["p95_increase"] == _ratio(-100, 1000, -1000)


def test_unmeasured_recording_time_stays_unknown(judge):
    result = judge(["feature"], ["feature"], recording_person_us=None)
    assert result["verdict"] == "inconclusive"
    assert result["metrics"]["overhead"]["recording_share"] == _ratio(None, 28_800_000_000, None)


def test_displayed_increase_does_not_hide_a_threshold_miss(judge):
    result = judge(["feature"], ["feature"], before_us=[10**6] * 20, after_us=[1_010_001] * 20)
    assert result["verdict"] == "missed"
    assert result["metrics"]["overhead"]["p95_increase"] == _ratio(10_001, 10**6, 101)


def _with(path, value):
    reference = _reference(["feature"])
    target = reference
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return reference


@pytest.mark.parametrize(
    "reference",
    [
        None,
        [],
        {},
        _with(("note",), _SECRET),
        _with(("representative",), 1),
        _with(("expected",), None),
        _with(("expected",), _reference(["feature"])["expected"] * 2),
        _with(("expected", 0), _SECRET),
        _with(("expected", 0, "note"), _SECRET),
        _with(("expected", 0, "work"), True),
        _with(("expected", 0, "event"), 0),
        _with(("expected", 0, "category"), "unknown"),
        _with(("expected", 0, "category"), _SECRET),
        _with(("expected", 0, "category"), ["feature"]),
        _with(("expected", 0, "category"), False),
        _with(("overhead",), None),
        _with(("overhead",), {}),
        _with(("overhead", "note"), _SECRET),
        _with(("overhead", "private_fields"), -1),
        _with(("overhead", "private_fields"), False),
        _with(("overhead", "extra_cost_nano_usd"), 0.5),
        _with(("overhead", "extra_model_calls"), 2**63),
        _with(("overhead", "before_us"), None),
        _with(("overhead", "before_us"), [1000] * 19),
        _with(("overhead", "before_us"), [-1] * 20),
        _with(("overhead", "after_us"), [None] * 20),
        _with(("overhead", "after_us"), _SECRET),
        _reference(["feature"], before_us=[], after_us=[]),
        _reference(["feature"], recording_person_minutes=1),
        _with(("transmissions",), {}),
        _with(("transmissions",), [_SECRET]),
        _with(("transmissions",), _requests({1: 2}) * 2),
        _with(("transmissions",), _requests({1: 0})),
        _with(("transmissions",), _requests({1: None})),
        _with(("transmissions",), _requests({1: True})),
        _with(("transmissions",), _requests({0: 1})),
        _with(("transmissions",), [_requests({1: 2})[0] | {"note": _SECRET}]),
    ],
)
def test_malformed_reference_is_rejected_without_echoing_input(reference):
    with pytest.raises(ValueError) as error:
        audit.evaluate([], reference)
    assert str(error.value) in ("invalid_record", "invalid_count")


def test_unexpected_observation_fields_are_not_copied(monkeypatch):
    rows = [dict(row, note=_SECRET, activity=_SECRET) for row in _rows(["feature"])]
    monkeypatch.setattr(audit, "observations", lambda _: rows)
    result = audit.evaluate([], _reference(["feature"]))
    assert result["verdict"] == "met"
    assert _SECRET not in json.dumps(result)
