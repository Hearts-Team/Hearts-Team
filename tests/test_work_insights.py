import json

import pytest

from tools.work_log.focus import PHASES
from tools.work_log.insights import _metrics, report
from tools.work_log.report import status


def _item(work, group, *events, revision="private-revision"):
    return {
        "work": work,
        "issue": 42,
        "group": group,
        "case": f"private-case-{work}",
        "revision": revision,
        "conditions_hash": "a" * 64,
        "started_us": 1,
        "events": [dict(event=i, **event) for i, event in enumerate(events, 1)],
    }


def _check(name, passed=False):
    return {"kind": "check", "name": name, "passed": passed}


def _ready(work):
    return _item(
        work,
        "maintenance",
        *(_check(k, True) for k in ("safety", "quality", "ux", "regression", "recovery")),
        *({"kind": "time", "phase": phase, "minutes": 1} for phase in sorted(PHASES)),
        {"kind": "finish", "ended_us": 100},
    )


def _candidate(work, **fields):
    return {
        "work": work,
        "unit": "person_minutes",
        "frequency": 10,
        "savings": 8,
        "confidence_bp": 5000,
        "implementation_minutes": 3,
        "maintenance_minutes": 1,
        **fields,
    }


def test_conflicting_checks_preserve_actions_blockers_and_regressions_across_versions():
    unsafe = _item(4, "product", _check("effect"), _check("regression"), _check("effect", True))
    broken = _item(3, "product", _check("regression"), revision="before") | {"case": unsafe["case"]}
    items = [_ready(1), _item(2, "maintenance"), broken, unsafe, _item(5, "maintenance")]
    candidates = [_candidate(i) for i in range(1, 5)]
    result = report(items, {"candidates": candidates})
    assert result == report(items[::-1], {"candidates": candidates[::-1]})
    assert result["priorities"] == {"P0": 1, "P1": 1, "P2": 2, "P3": 1}
    assert [row["work"] for row in result["work"]] == [4, 3, 2, 5, 1]
    assert result["metrics"]["actions"][result["work"][2]["next"]] == 2
    assert result["metrics"]["recurring_regressions"] == [[4, 3]]
    assert len(result["metrics"]["groups"]["product"]) == 2
    assert result["ranking"]["blocked"] == [
        {"work": 4, "priority": "P0"},
        {"work": 3, "priority": "P1"},
        {"work": 2, "priority": "P2"},
    ]
    assert result["ranking"]["by_unit"] == {"person_minutes": [{"work": 1, "score": 10}]}
    assert all(value not in json.dumps(result) for value in ("private-", "a" * 64, "before"))


def test_milestones_preserve_unstarted_issues_and_unplanned_work_without_changing_ranking():
    items = [
        _ready(1),
        _item(2, "product", _check("privacy")),
        _item(3, "maintenance") | {"issue": 90},
    ]
    plan = {"milestones": [{"milestone": 8, "issues": [42, 43]}, {"milestone": 9, "issues": [44]}]}
    result = report(items, plan)
    first, empty, outside = result["metrics"]["milestones"]
    assert first == {
        "milestone": 8,
        "issues": [42, 43],
        "without_work": [43],
        "works": [2, 1],
        "priorities": {"P0": 1, "P1": 0, "P2": 0, "P3": 1},
    }
    assert empty["without_work"] == [44] and not empty["works"]
    assert outside["milestone"] is None and outside["issues"] == [90]
    assert outside["works"] == [3] and outside["priorities"]["P2"] == 1
    assert result["work"] == report(items)["work"]
    candidates = {"candidates": [_candidate(1)]}
    assert report(items, plan | candidates)["ranking"] == report(items, candidates)["ranking"]


@pytest.mark.parametrize(
    "milestones",
    [
        None,
        [],
        [None],
        [{"milestone": 0, "issues": [1]}],
        [{"milestone": True, "issues": [1]}],
        [{"milestone": 1, "issues": []}],
        [{"milestone": 1, "issues": [False]}],
        [{"milestone": 1, "issues": [2**63]}],
        [{"milestone": 1, "issues": [1, 1]}],
        [{"milestone": 1, "issues": [1]}, {"milestone": 2, "issues": [1]}],
        [{"milestone": 1, "issues": [1]}, {"milestone": 1, "issues": [2]}],
        [{"milestone": 1, "issues": [1], "name": "secret"}],
    ],
)
def test_reject_malformed_or_ambiguous_milestones(milestones):
    with pytest.raises(ValueError) as error:
        report([], {"milestones": milestones})
    assert "secret" not in str(error.value)


def test_only_confirmed_time_counts_and_precision_is_not_rounded_per_span():
    work = _item(
        1,
        "maintenance",
        {"kind": "focus", "activity": "measure", "at_us": 1},
        {"kind": "pause", "span": 1, "at_us": 1_000_001},
        {"kind": "confirm", "span": 1, "phase": None, "minutes": None},
        {"kind": "focus", "activity": "measure", "at_us": 1_000_001},
        {"kind": "pause", "span": 4, "at_us": 2_000_001},
        {"kind": "confirm", "span": 4, "phase": None, "minutes": None},
        {"kind": "focus", "activity": "restore", "at_us": 2_000_001},
        {"kind": "pause", "span": 7, "at_us": 902_000_001},
        {"kind": "time", "phase": "rework", "minutes": 5},
    )
    result = report([work])
    metrics = result["metrics"]["groups"]["maintenance"][0]
    assert result["categories"]["recovery"] == 1
    assert metrics["focus"]["pending"] == 1
    assert metrics["focus"]["confirmed_us"]["measurement"]["observed"] == 2_000_000
    assert metrics["reason_minutes"]["measurement"]["observed"] == 1
    assert metrics["person_minutes"]["review"]["observed"] == 1
    assert metrics["person_minutes"]["rework"]["observed"] == 5
    assert metrics["person_minutes"]["recovery"] == {"observed": None, "unknown": 1}
    assert metrics["missing"]["focus"] == 1


def test_partial_machine_signals_do_not_imply_approval_billing_or_work_time():
    role = {
        "requests": 2,
        "retries": 1,
        "input_tokens": 20,
        "output_tokens": 10,
        "cache_read_tokens": 12,
        "cache_write_tokens": None,
        "wait_us": 30,
        "sdk_us": 70,
    }
    run = {
        "kind": "run",
        "run": 1,
        "total_requests": 2,
        "ledger_requests": 2,
        "retries": 1,
        "input_tokens": 20,
        "output_tokens": 10,
        "estimated_nano_usd": 28,
        "duration_us": 100,
        "source_hash": "e" * 64,
        "outcome": "failed",
        "signals": {
            "roles": {"agent": role},
            "stages": {"memory": {"count": 1, "failed": 1, "duration_us": 50}},
            "counters": {"approvals": 1, "recovery_us": 40, "memory_reads": 0},
        },
    }
    item = _item(1, "product", run, {"kind": "bill", "part": "setup", "nano_usd": 0})
    result = report([item, _item(2, "product")])
    metrics = result["metrics"]["groups"]["product"][0]
    assert metrics["usage"]["tokens"] == {"observed": 30, "unknown": 1}
    assert metrics["billed_nano_usd"]["model"] == {"observed": None, "unknown": 2}
    assert metrics["billed_nano_usd"]["setup"] == {"observed": 0, "unknown": 1}
    assert metrics["roles"]["agent"]["wait_us"] == {"observed": 30, "unknown": 1}
    assert metrics["roles"]["agent"]["cache_write_tokens"]["unknown"] == 2
    assert metrics["stages"]["memory"]["failed"]["observed"] == 1
    assert metrics["counters"]["recovery_us"]["observed"] == 40
    assert metrics["checks"]["approval"] == {"passed": 0, "failed": 0, "unknown": 2}
    assert metrics["outcomes"] == {"failed": 1}
    assert "person_minutes" not in metrics and metrics["wall_us"]["observed_p95"] is None
    assert "e" * 64 not in json.dumps(result)


def test_memory_counts_do_not_treat_unmeasured_product_work_as_a_pass_or_zero():
    rows = status([_item(i, "product") for i in range(1, 4)])
    rows[0]["facts"]["memory"] = {
        "planned": 5,
        "passed": 2,
        "failed": 1,
        "not_run": 1,
        "unjudged": 1,
        "reviews": 0,
        "unresolved": 2,
    }
    rows[1]["facts"]["memory"] = dict(rows[0]["facts"]["memory"], passed=3, failed=0, reviews=1)
    memory = _metrics("product", rows)["memory"]
    assert memory["planned"] == {"observed": 10, "unknown": 1}
    assert memory["passed"] == {"observed": 5, "unknown": 1}
    assert memory["failed"] == {"observed": 1, "unknown": 1}
    assert memory["reviews"] == {"observed": 1, "unknown": 1}
    assert memory["unresolved"] == {"observed": 4, "unknown": 1}


def test_latest_pr_changes_count_once_and_prior_failure_blocks_ranking():
    pr = {
        "kind": "pr",
        "pr": 7,
        "head": "d" * 40,
        "ci": "pass",
        "changed_files": 3,
        "additions": 8,
        "deletions": 2,
        "signals": {
            "roles": {},
            "stages": {},
            "counters": {"observed_prs": 1, "first_pass": 1, "review_changes": 2},
        },
    }
    failed = {k: v for k, v in pr.items() if k != "signals"} | {"ci": "fail"}
    result = report([_item(1, "development", failed, pr)])
    metrics = result["metrics"]["groups"]["development"][0]
    assert metrics["changes"]["changed_files"]["observed"] == 3
    assert metrics["checks"]["ci"]["failed"] == 1
    assert metrics["counters"]["review_changes"]["observed"] == 2
    assert metrics["counters"]["first_pass"]["observed"] == 0
    assert result["categories"]["verification"] == 1


def test_rank_distinct_units_with_exact_scores_before_display_rounding():
    candidates = [
        _candidate(1, savings=2**63 - 2),
        _candidate(2, savings=2**63 - 1),
        _candidate(2, unit="tokens", confidence_bp=0),
        _candidate(1, unit="tokens", frequency=1),
    ]
    result = report([_ready(1), _ready(2)], {"candidates": candidates})
    ranked = result["ranking"]["by_unit"]
    assert [row["work"] for row in ranked["person_minutes"]] == [2, 1]
    assert ranked["tokens"] == [{"work": 1, "score": 1}, {"work": 2, "score": 0}]


@pytest.mark.parametrize(
    "plan",
    [
        [],
        {"candidates": None},
        {"candidates": [], "private": "secret"},
        {"candidates": [None]},
        {"candidates": [_candidate(1)] * 2},
        {"candidates": [_candidate(2)]},
        {"candidates": [_candidate(True)]},
        {"candidates": [_candidate(1, unit=["secret"])]},
        {"candidates": [_candidate(1, savings=True)]},
        {"candidates": [_candidate(1, frequency=2**63)]},
        {"candidates": [_candidate(1, confidence_bp=10001)]},
        {"candidates": [_candidate(1, implementation_minutes=0, maintenance_minutes=0)]},
        {"candidates": [_candidate(1, maintenance_minutes=-1)]},
        {"candidates": [_candidate(1, private="secret")]},
    ],
)
def test_reject_malformed_plan_even_for_blocked_work_without_echo(plan):
    with pytest.raises(ValueError) as error:
        report([_item(1, "maintenance")], plan)
    assert "secret" not in str(error.value)
