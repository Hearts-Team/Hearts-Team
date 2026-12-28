"""두 실행의 가상 JSONL만 읽는다. 모델과 DB는 쓰지 않는다."""

import json

import pytest

from examples.memory_scenes import SCENES
from tools.memory_lab.__main__ import main

CORRECT = "회의는 며칠에 하는 게 좋을까요?"
INCORRECT = "회의는 몇일에 하는게 좋을까요?"


def result(number, r1="pass", **changes):
    return {
        "scene": number,
        "goal": SCENES[number - 1].goal,
        "records": 440,
        "clock": "2026-12-24T09:00:00+09:00",
        "model": "test-model",
        "fixture_hash": "a" * 64,
        "status": "completed",
        "answer": CORRECT if number == 10 else "private-answer",
        "grades": {
            "R1": {"verdict": r1, "reason": "private-reason"},
            "R2": {"verdict": "pass"},
            "R3": {"verdict": "none"},
            "R4": {"verdict": "none"},
        },
        "task_verdict": "pass" if number == 10 else None,
    } | changes


def _run(tmp_path, capsys, before, after, *, code, strict=False) -> tuple[str, str]:
    args = ["compare-scenes"]
    if strict:
        args.append("--fail-on-regression")
    for side, rows in (("before", before), ("after", after)):
        path = tmp_path / f"{side}.jsonl"
        data = rows if isinstance(rows, str) else "".join(json.dumps(row) + "\n" for row in rows)
        path.write_text(data, encoding="utf-8")
        args.extend([f"--{side}", str(path)])
    assert main(args) == code
    out, err = capsys.readouterr()
    for marker in ("private", str(tmp_path), "test-model", "a" * 64, "2026-12-24"):
        assert marker not in out + err
    for answer in (CORRECT, INCORRECT):
        assert answer not in out + err and json.dumps(answer) not in out + err
    return out, err


def compare(tmp_path, capsys, before, after, *, code, strict=False) -> dict:
    out, err = _run(tmp_path, capsys, before, after, code=code, strict=strict)
    assert not err
    return json.loads(out)


def test_pairs_by_number_and_combines_spelling_with_grades(tmp_path, capsys):
    before = [result(n, "fail" if n in (1, 3, 7) else "pass") for n in range(1, 11)]
    after = [result(n, "fail" if n in (2, 3, 4) else "pass") for n in range(10, 0, -1)]
    after[0] = result(10, answer=INCORRECT, task_verdict="fail")
    default = compare(tmp_path, capsys, before, after, code=0)
    assert default == {
        "planned": 10,
        "paired": 10,
        "regressions": [2, 4, 10],
        "improvements": [1, 7],
        "unchanged": [3, 5, 6, 8, 9],
        "failures": [
            {"scene": 1, "before": ["R1"], "after": []},
            {"scene": 2, "before": [], "after": ["R1"]},
            {"scene": 3, "before": ["R1"], "after": ["R1"]},
            {"scene": 4, "before": [], "after": ["R1"]},
            {"scene": 7, "before": ["R1"], "after": []},
            {"scene": 10, "before": [], "after": ["task"]},
        ],
        "unpaired": [],
    }
    assert compare(tmp_path, capsys, before, after, code=1, strict=True) == default | {
        "new_failures": [
            {"scene": 2, "rules": ["R1"]},
            {"scene": 4, "rules": ["R1"]},
            {"scene": 10, "rules": ["task"]},
        ],
        "lost_grades": [],
    }


def test_strict_detects_new_failures_even_on_already_failing_scenes(tmp_path, capsys):
    before = [result(n, "fail" if n in (1, 2, 10) else "pass") for n in range(1, 11)]
    after = [result(n, "fail" if n == 2 else "pass") for n in range(1, 11)]
    after[0]["grades"]["R2"]["verdict"] = "fail"
    after[1]["grades"]["R4"]["verdict"] = "fail"
    after[9] = result(10, "fail", answer=INCORRECT, task_verdict="fail")
    after[9]["grades"]["R3"]["verdict"] = "fail"
    after.reverse()
    default = compare(tmp_path, capsys, before, after, code=0)
    assert default["paired"] == 10 and default["regressions"] == []
    assert compare(tmp_path, capsys, before, after, code=1, strict=True) == default | {
        "new_failures": [
            {"scene": 1, "rules": ["R2"]},
            {"scene": 2, "rules": ["R4"]},
            {"scene": 10, "rules": ["R3", "task"]},
        ],
        "lost_grades": [],
    }


def test_strict_rejects_lost_grades_even_when_a_failure_disappears(tmp_path, capsys):
    before = [result(n, "fail" if n == 2 else "pass") for n in range(1, 11)]
    after = [result(n, "none" if n <= 2 else "pass") for n in range(1, 11)]
    report = compare(tmp_path, capsys, before, after, code=1, strict=True)
    assert report["paired"] == 10 and report["improvements"] == [2]
    assert report["new_failures"] == []
    assert report["lost_grades"] == [
        {"scene": 1, "rules": ["R1"]},
        {"scene": 2, "rules": ["R1"]},
    ]


def test_strict_allows_existing_failure_fix_and_new_pass(tmp_path, capsys):
    before = [result(n, "fail" if n <= 2 else "pass") for n in range(1, 11)]
    after = [result(n, "fail" if n == 1 else "pass") for n in range(1, 11)]
    after[2]["grades"]["R3"]["verdict"] = "pass"
    report = compare(tmp_path, capsys, before, after, code=0, strict=True)
    assert report["paired"] == 10 and report["improvements"] == [2]
    assert report["new_failures"] == report["lost_grades"] == []


@pytest.mark.parametrize("strict", [False, True])
def test_incomplete_runs_keep_both_sides_and_missing_scenes(tmp_path, capsys, strict):
    before = [
        {"scene": 1, "goal": SCENES[0].goal, "error": "private-error"},
        result(2, status="waiting_approval"),
        result(3, grade_error="private-grader"),
        result(4, grades={}),
        result(5),
        result(6),
    ]
    after = [
        result(1, status="failed"),
        result(3),
        result(4),
        result(5),
        result(6),
        result(7, "fail"),
    ]
    del before[4]["grades"]["R4"]
    for grade in after[4]["grades"].values():
        grade["verdict"] = "none"
    report = compare(tmp_path, capsys, before, after, code=1, strict=strict)
    if strict:
        assert report["new_failures"] == report["lost_grades"] == []
    assert report["planned"] == 10 and report["paired"] == 0
    assert report["regressions"] == report["improvements"] == report["unchanged"] == []
    assert [item["scene"] for item in report["unpaired"]] == list(range(1, 11))
    assert [item["reasons"] for item in report["unpaired"]] == [
        ["before.error", "after.failed"],
        ["before.waiting_approval", "after.missing"],
        ["before.grade_error"],
        ["before.ungraded"],
        ["before.ungraded"],
        ["after.no_applicable_grade"],
        ["before.missing"],
        ["before.missing", "after.missing"],
        ["before.missing", "after.missing"],
        ["before.missing", "after.missing"],
    ]


def test_legacy_conditions_and_missing_task_check_cannot_win(tmp_path, capsys):
    before = [result(n, "fail") for n in range(1, 11)]
    after = [result(n) for n in range(1, 11)]
    for rows in (before, after):
        for key in ("clock", "model", "fixture_hash", "task_verdict"):
            del rows[0][key]
        del rows[9]["task_verdict"]
    after[1]["model"] = "private-model"
    after[2]["clock"] = "2026-12-24T00:00:00+00:00"  # 같은 순간, 다른 현지 시각
    after[3]["fixture_hash"] = "b" * 64
    after[4]["goal"] = "private-goal"
    after[5]["records"] += 1
    after[6]["task_verdict"] = "pass"
    after[7]["answer"] = ""
    report = compare(tmp_path, capsys, before, after, code=1)
    assert report["paired"] == 1 and report["improvements"] == [9]
    assert {row["scene"]: row["reasons"] for row in report["unpaired"]} == {
        1: ["before.missing_metadata", "after.missing_metadata"],
        2: ["model_mismatch"],
        3: ["clock_mismatch"],
        4: ["fixture_hash_mismatch"],
        5: ["after.goal_mismatch"],
        6: ["records_mismatch"],
        7: ["after.unexpected_task_verdict"],
        8: ["after.missing_answer"],
        10: ["before.missing_task_verdict", "after.missing_task_verdict"],
    }


def test_correct_spelling_does_not_override_a_rule_failure(tmp_path, capsys):
    before = [result(10, answer=INCORRECT, task_verdict="fail")]
    report = compare(tmp_path, capsys, before, [result(10, "fail")], code=1)
    assert report["unchanged"] == [10] and not report["improvements"]


def test_rule_swap_and_unpaired_failures_are_visible(tmp_path, capsys):
    before = [result(2, "fail"), result(10, answer=INCORRECT, task_verdict="fail")]
    after = [result(2), result(3, "fail")]
    after[0]["grades"]["R4"]["verdict"] = "fail"
    report = compare(tmp_path, capsys, before, after, code=1)
    assert report["paired"] == 1 and report["unchanged"] == [2]
    assert report["failures"] == [
        {"scene": 2, "before": ["R1"], "after": ["R4"]},
        {"scene": 3, "before": [], "after": ["R1"]},
        {"scene": 10, "before": ["task"], "after": []},
    ]


@pytest.mark.parametrize("answer", [CORRECT, INCORRECT])
def test_same_answer_with_conflicting_task_verdict_is_not_a_win(tmp_path, capsys, answer):
    before = [result(10, answer=answer, task_verdict="fail")]
    after = [result(10, answer=answer, task_verdict="pass")]
    report = compare(tmp_path, capsys, before, after, code=1)
    assert not report["paired"] and not report["improvements"]
    side = "before" if answer == CORRECT else "after"
    assert report["unpaired"][-1] == {"scene": 10, "reasons": [f"{side}.task_verdict_mismatch"]}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize(
    "broken",
    [
        [result(1), result(1, "fail")],
        [result(1, scene=0)],
        [result(1, scene=11)],
        [result(1, scene=True)],
        [result(1, "private-verdict")],
        [result(10, task_verdict="none")],
        [result(1, fixture_hash="private-hash")],
        '{"scene": 1, "answer": "private-answer"',
        '{"scene": 1, "scene": 2, "goal": "private-goal"}',
    ],
)
def test_rejects_invalid_input_without_row_contents(tmp_path, capsys, broken, strict):
    out, err = _run(tmp_path, capsys, [result(1)], broken, code=2, strict=strict)
    assert not out and err.startswith("after:")
