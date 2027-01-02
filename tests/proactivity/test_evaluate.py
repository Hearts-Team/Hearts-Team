import json
from pathlib import Path

import pytest

from .evaluate import Score, grade, interval

FILES = sorted(Path(__file__).parent.glob("scenarios_*.json"))


def perfect(scenario):
    """정답과 똑같은 결과."""
    outcome = {True: "needed", False: "not_needed", None: "unknown"}
    first = {}
    for n in scenario["notices"]:
        first.setdefault(n.get("case") or n["id"], n["id"])
    checks = [
        {
            "at": c["at"],
            "expected": c["signals"],
            "found": [
                {"kind": kind, "notices": [first[x] for x in cases], "verdict": "raised"}
                for kind, *cases in c["signals"]
            ],
        }
        for c in scenario["checks"]
    ]
    saved = {
        n["id"]: {"outcome": outcome[n["needed"]], "case_id": n.get("case")}
        for n in scenario["notices"]
    }
    return {"name": scenario["name"], "notices": saved, "checks": checks}


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.stem)
def test_scenarios_can_be_graded_and_a_perfect_answer_has_no_mistakes(path):
    scenarios = json.loads(path.read_text(encoding="utf-8"))
    for score in grade(scenarios, [perfect(s) for s in scenarios]).values():
        assert score.hit and not score.mistakes


def test_wrong_and_missed_are_counted_apart():
    [scenario] = [
        {
            "name": "x",
            "notices": [
                {"id": "a", "needed": True, "case": "가"},
                {"id": "b", "needed": True, "case": "가"},
                {"id": "c", "needed": False},
                {"id": "d", "needed": True},
            ],
            "checks": [],
        }
    ]
    saved = {
        "a": {"outcome": "needed", "case_id": "1"},
        "b": {"outcome": "not_needed", "case_id": "2"},
        "c": {"outcome": "needed", "case_id": "1"},
        "d": {"outcome": "unknown", "case_id": None},
    }
    scores = grade([scenario], [{"name": "x", "notices": saved, "checks": []}])
    needed, groups = scores["알아야 하는 소식"], scores["사건으로 묶기"]
    assert (needed.hit, needed.wrong, needed.missed, needed.unsure) == (1, 1, 1, 1)
    assert (groups.hit, groups.wrong, groups.missed) == (0, 1, 1)
    assert "정밀도 1/2 = 50%" in needed.report() and "모르겠음 1" in needed.report()


def test_perfect_score_on_few_cases_is_not_certain():
    low, high = interval(17, 17)
    assert 0.81 < low < 0.82 and high == pytest.approx(1)
    assert interval(0, 0) == (0, 1)
    assert Score().report() == "정밀도 없음(0개), 재현율 없음(0개)"
