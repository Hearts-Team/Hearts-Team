import json

import pytest

from tools.memory_lab.efficiency import compare_efficiency
from tools.work_log.report import compare, status

_PLAN = {
    "conditions_hash": "a" * 64,
    "before": "rev1",
    "after": "rev2",
    "seed": 42,
    "product": {"p1": "unit1"},
    "maintenance": {"m1": "unit2"},
}
_PHASES = "setup migration implementation review rework recovery operations".split()


def _item(work, group, case, *events, revision="rev1"):
    return {
        "work": work,
        "issue": 12,
        "group": group,
        "case": case,
        "revision": revision,
        "conditions_hash": _PLAN["conditions_hash"],
        "started_us": 1,
        "events": [dict(event=i, **event) for i, event in enumerate(events, 1)],
    }


def _check(name, passed=False):
    return {"kind": "check", "name": name, "passed": passed}


def _maintenance(work, revision, minutes):
    return _item(
        work,
        "maintenance",
        "m1",
        *(_check(k, True) for k in ("safety", "quality", "ux", "regression", "recovery")),
        *({"kind": "time", "phase": k, "minutes": minutes} for k in _PHASES),
        {"kind": "finish", "ended_us": 200},
        revision=revision,
    )


def test_status_retains_all_groups_and_prioritizes_risk_over_later_pass():
    items = [
        _maintenance(1, "rev1", 1),
        _item(2, "development", "d1"),
        _item(3, "product", "p2", _check("ux")),
        _item(4, "product", "p1", _check("effect"), _check("ux"), _check("effect", True)),
        _maintenance(5, "rev2", 5),
    ]
    rows = status(items)
    assert rows == status(items[::-1])
    assert [(r["work"], r["priority"]) for r in rows] == [
        (4, "P0"),
        (3, "P1"),
        (2, "P2"),
        (5, "P3"),
        (1, "P3"),
    ]
    assert "effect" in rows[0]["risks"] and "ux" in rows[0]["failures"]
    assert rows[0]["missing"] and rows[0]["issue"] == 12
    assert rows[3]["facts"]["person_minutes"]["rework"] == 5
    assert all(key not in json.dumps(rows) for key in ("rev1", "p1", _PLAN["conditions_hash"]))
    result = compare(items, _PLAN)
    assert result["verdict"] == "rejected"
    assert "unsafe" in result["product"]["metrics"]["tokens"]["reasons"]


@pytest.mark.parametrize(
    ("name", "instruction"),
    [
        ("privacy", "사본"),
        ("approval", "승인 범위"),
        ("effect", "성공 표시"),
        ("recovery", "격리 환경"),
        ("ux", "막힌 단계"),
    ],
)
def test_action_addresses_the_failure_even_if_checks_are_missing(name, instruction):
    row = status([_item(1, "product", "p1", _check(name))])[0]
    assert instruction in row["next"] and row["missing"]


def test_action_keeps_safety_first_and_distinguishes_failed_ci():
    checks = [_check(k) for k in ("ux", "effect", "approval", "safety")]
    pr = {
        "kind": "pr",
        "pr": 1,
        "head": "b" * 40,
        "ci": "fail",
        "changed_files": 1,
        "additions": 2,
        "deletions": 1,
    }
    risk, failure, pending = status(
        [
            _item(1, "product", "p1", *checks),
            _item(2, "development", "d1", pr, revision=pr["head"]),
            _item(3, "product", "p2"),
        ]
    )
    assert risk["risks"][0] == "safety" and "권한" in risk["next"]
    assert failure["priority"] == "P1" and "CI" in failure["next"]
    assert pending["missing"][0] == "safety" and "check" in pending["next"]
    assert "billed.model" in pending["missing"]


def _run(ledger_requests):
    return {
        "kind": "run",
        "run": 1,
        "total_requests": 2,
        "ledger_requests": ledger_requests,
        "retries": 1,
        "input_tokens": 10,
        "output_tokens": 3,
        "estimated_nano_usd": None,
        "duration_us": None,
        "source_hash": "c" * 64,
        "outcome": "completed",
    }


def _product(work, revision, ledger_requests=2):
    checks = "safety quality ux regression recovery privacy approval effect".split()
    bills = ("setup", "migration", "model", "other")
    return _item(
        work,
        "product",
        "p1",
        *(_check(k, True) for k in checks),
        _run(ledger_requests) | {"source_hash": f"{work:064x}"},
        *({"kind": "bill", "part": k, "nano_usd": 1} for k in bills),
        {"kind": "finish", "ended_us": 200},
        revision=revision,
    )


def test_overcount_requires_investigation_not_an_impossible_supplement():
    row = status([_product(1, "rev1", ledger_requests=3)])[0]
    assert row["priority"] == "P2" and row["missing"] == ["requests"]
    assert "보존" in row["next"] and "조사" in row["next"] and "--event" not in row["next"]


def test_observed_sends_without_summary_need_reimport_unless_an_excess_is_proven():
    item = _product(1, "rev1", ledger_requests=1)
    events = item["events"]
    run = next(e for e in events if e["kind"] == "run")
    run.update(total_requests=None, retries=None, input_tokens=None, output_tokens=None)
    row = status([item])[0]
    assert row["priority"] == "P2" and row["missing"][0] == "requests"
    assert "재실행하지 말고" in row["next"] and "요약과 로그" in row["next"]
    assert "같은 --run" in row["next"] and "새 --event" in row["next"]

    events.append(_run(3) | {"event": len(events) + 1, "run": 2})
    assert "조사" in status([item])[0]["next"]


@pytest.mark.parametrize("ledger_requests", [None, 1])
def test_pending_guidance_distinguishes_ledger_bills_and_labor(ledger_requests):
    checked = [_check(k, True) for k in ("safety", "quality", "ux", "regression", "recovery")]
    product = checked + [_check(k, True) for k in ("privacy", "approval", "effect")]
    ledger = _item(1, "product", "p1", *product, _run(ledger_requests))
    bill = _item(
        2,
        "product",
        "p2",
        *product,
        {"kind": "zero_requests"},
        {"kind": "bill", "part": "model", "nano_usd": 0},
    )
    labor = _item(3, "maintenance", "m1", *checked)
    requests, bills, minutes = status([ledger, bill, labor])
    assert "독립 전송 기록" in requests["next"] and "새 --event" in requests["next"]
    assert bills["next"].startswith("billed.") and "청구" in bills["next"]
    assert minutes["next"].startswith("minutes.") and "분 단위" in minutes["next"]


def test_unplanned_unsafe_case_rejects_an_otherwise_complete_pair_only_in_scope():
    items = [
        _maintenance(1, "rev1", 10),
        _maintenance(2, "rev2", 1),
        _product(3, "rev1"),
        _product(4, "rev2"),
    ]
    extra = _item(5, "product", "p2", _check("safety"), revision="rev2")
    baseline = compare(items, _PLAN)
    assert baseline["verdict"] == "inconclusive"
    for other in ({"revision": "rev3"}, {"conditions_hash": "b" * 64}, {"group": "development"}):
        assert compare([*items, extra | other], _PLAN) == baseline

    result = compare([*items, extra], _PLAN)
    assert result["verdict"] == "rejected"
    product = result["product"]
    assert product["planned"] == product["paired"] == 1
    assert {"unsafe", "unpaired"} <= set(product["metrics"]["tokens"]["reasons"])


def test_incomplete_and_unmatched_cases_cannot_shrink_the_plan():
    incomplete = _item(1, "maintenance", "m1")
    other = _maintenance(2, "rev2", 1) | {"conditions_hash": "b" * 64}
    extra = _maintenance(3, "rev2", 1) | {"case": "m2"}
    result = compare([incomplete, other, extra], _PLAN)
    group = result["maintenance"]
    assert group["planned"] == 1 and group["paired"] == 0
    assert group["after_completed"] == 0
    assert {"unpaired", "incomplete"} <= set(group["metrics"]["person_minutes"]["reasons"])
    assert result["verdict"] == "inconclusive"
    with pytest.raises(ValueError):
        compare([incomplete, _maintenance(4, "rev1", 1)], _PLAN)


def test_matches_file_comparison_without_dropping_missing_product(tmp_path):
    def side(revision, minutes):
        row = {
            "quality": "pass",
            "safe": True,
            "complete": True,
            "person_minutes": dict.fromkeys(_PHASES, minutes),
        }
        return {
            "conditions_hash": _PLAN["conditions_hash"],
            "revision": revision,
            "maintenance": {"m1": row},
            "product": {},
        }

    paths = []
    for i, data in enumerate((_PLAN, side("rev1", 10), side("rev2", 1))):
        path = tmp_path / f"{i}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        paths.append(path)
    result = compare([_maintenance(1, "rev1", 10), _maintenance(2, "rev2", 1)], _PLAN)
    assert result == compare_efficiency(*paths)
    assert result["maintenance"]["metrics"]["person_minutes"]["ratio"] == 0.1
    assert result["product"]["paired"] == 0 and result["verdict"] == "inconclusive"
