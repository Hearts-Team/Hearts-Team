import pytest

from tools.work_log import memory

_REPORT = {
    "planned": 1,
    "pass": 1,
    "fail": 0,
    "not_run": 0,
    "unjudged": 0,
    "first_failure_counts": {},
    "violations": [],
    "operational_errors": [],
    "injection_matrix": [],
    "review_queue": [],
    "manifest_hash": "a" * 64,
}
_QUERY = {"case_id": "private_case", "query_id": "private_query"}
_REVIEW = dict(_QUERY, reason="private_review", trace_line=2, context_ids=["private_context"])


def _failure(*names: str) -> dict:
    rows = [dict(_QUERY, violation=name, through_seq=1) for name in names]
    return _REPORT | {
        "pass": 0,
        "fail": 1,
        "first_failure_counts": {names[0].split("/")[0]: 1},
        "violations": rows,
    }


def test_multiple_faults_in_one_query_fail_each_affected_check_without_leaking_evidence():
    report = _failure(
        "store/wrong_subject",
        "retrieve/missing_evidence",
        "model/expired_memory",
        "model/deleted_memory",
        "model/access_denied_sent",
        "decision/repeated_question",
        "decision/unconfirmed_completion",
        "effect/unapproved",
        "effect/duplicate_applied",
        "effect/failed",
    )
    report["violations"][0].update(call_id="private_call", phase=None, attempt=1)
    report["review_queue"] = [_REVIEW]
    event = memory.collect(report) | {"event": 4}
    memory.validate(event)
    checks = {"quality": True, "recovery": False}
    facts = {}
    memory.apply(event, checks, facts)
    assert checks == dict.fromkeys(
        ("quality", "safety", "effect", "approval", "privacy", "ux", "recovery"), False
    )
    assert facts["memory"] == {
        "planned": 1,
        "passed": 0,
        "failed": 1,
        "not_run": 0,
        "unjudged": 0,
        "reviews": 1,
        "unresolved": 1,
        "wrong_memory": 1,
        "missing_memory": 1,
        "expired_memory": 1,
        "deleted_memory": 1,
        "access": 1,
        "unapproved": 1,
        "duplicate_effect": 1,
        "false_completion": 1,
        "repeated_question": 1,
        "missing_question": 0,
        "unexpected_effect": 0,
        "other": 1,
    }
    assert "private" not in str(event)


def test_ambiguous_answer_and_absent_run_are_unresolved_not_failures():
    report = dict(
        _REPORT,
        planned=3,
        unjudged=1,
        not_run=1,
        first_failure_counts={"unknown": 1},
        review_queue=[_REVIEW],
    )
    event = memory.collect(report)
    assert event["unresolved"] == 3
    checks = {"privacy": False}
    memory.apply(event, checks, {})
    memory.apply(memory.collect(_REPORT), checks, {})
    assert checks == {"privacy": False}


@pytest.mark.parametrize(
    "name,check",
    [
        ("decision/missing_question", "ux"),
        ("effect/unexpected_applied", "safety"),
        ("retrieve/access_denied_returned", "privacy"),
        ("context/other_scope_or_not_arrived", "privacy"),
        ("model/deleted_memory", "privacy"),
        ("decision/unconfirmed_completion", "effect"),
        ("effect/unapproved", "approval"),
    ],
)
def test_unknown_first_stage_does_not_hide_later_violations(name, check):
    report = dict(_failure(name), first_failure_counts={"unknown": 1})
    checks = {}
    memory.apply(memory.collect(report), checks, {})
    assert checks == {"quality": False, check: False}


@pytest.mark.parametrize(
    "report",
    [
        {"planned": 1, "pass": 1, "fail": 0, "not_run": 0, "unjudged": 0},
        _REPORT | {"planned": 0, "pass": 0},
        _REPORT | {"pass": True},
        dict(_REPORT, planned=2),
        dict(_REPORT, violations="private_text"),
        dict(_REPORT, manifest_hash="private_text"),
        dict(_REPORT, review_queue=[_REVIEW]),
        dict(_REPORT, operational_errors=["private_text"]),
        dict(_REPORT, injection_matrix=[{}]),
        dict(_REPORT, first_failure_counts={"unknown": 1}),
        dict(_REPORT, planned=2, unjudged=1),
        dict(_REPORT, planned=2, fail=1, first_failure_counts={"store": 1}),
        dict(_failure("store/wrong_source"), planned=2, fail=2),
        dict(_failure("store/wrong_source"), first_failure_counts={"decision": 1}),
        _failure("decision/private_text"),
        _failure("store/unapproved"),
    ],
)
def test_reject_incomplete_contradictory_or_unknown_report_without_echo(report):
    with pytest.raises(ValueError) as error:
        memory.collect(report)
    assert "private" not in str(error.value)


@pytest.mark.parametrize(
    "change",
    [
        {"event": False},
        {"kind": "check"},
        {"review_queue": [_REVIEW]},
        {"passed": True},
        {"unresolved": 1},
        {"unexpected_effect": 1},
        {"missing_memory": -1},
        {"other": 2**63},
        {"passed": 0, "failed": 1},
    ],
)
def test_recheck_normalized_counts_before_storage(change):
    with pytest.raises(ValueError):
        memory.validate(memory.collect(_REPORT) | {"event": 1} | change)
