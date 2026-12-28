"""가상 장면의 두 실행을 장면 번호로 짝짓는다. 답변과 채점 근거는 출력하지 않는다."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from app.contracts import TaskStatus
from app.contracts._base import NonBlank
from examples.memory_scenes import SCENES, Scene
from tools.memory_lab.schema import Count, Row, Time, Violation, iter_rows


class _Grade(Row):
    verdict: Literal["pass", "fail", "none"]
    reason: str | None = None


class _Result(Row):
    # 선택한 기억, 검색어, 승인안 등 비교에 쓰지 않는 내용은 보관하지 않는다.
    model_config = ConfigDict(extra="ignore")

    scene: int = Field(ge=1, le=len(SCENES))
    goal: NonBlank
    status: TaskStatus | None = None
    error: str | None = None
    grade_error: str | None = None
    answer: str | None = None
    grades: dict[Literal["R1", "R2", "R3", "R4"], _Grade] = Field(default_factory=dict)
    task_verdict: Literal["pass", "fail"] | None = None
    records: Count | None = None
    model: NonBlank | None = None
    clock: Time | None = None
    fixture_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None


def _failures(row: _Result | None) -> list[str]:
    if row is None:
        return []
    failed: list[str] = sorted(key for key, grade in row.grades.items() if grade.verdict == "fail")
    if row.task_verdict == "fail":
        failed.append("task")
    return failed


def _read(path: Path, side: str) -> dict[int, _Result]:
    rows = {}
    try:
        for line, row in enumerate(iter_rows(path, _Result), 1):
            if row.scene in rows:
                raise Violation(side, line, "duplicate_scene")
            rows[row.scene] = row
    except Violation as error:
        raise Violation(side, error.line, error.rule) from None
    return rows


def _problem(row: _Result | None, scene: Scene) -> str | None:
    if row is None:
        return "missing"
    if row.status is not None and row.status != TaskStatus.COMPLETED:
        return row.status.value
    if row.error is not None:
        return "error"
    if row.status is None:
        return "missing_status"
    if row.grade_error is not None:
        return "grade_error"
    if not row.answer or not row.answer.strip():
        return "missing_answer"
    if len(row.grades) != 4:
        return "ungraded"
    if all(g.verdict == "none" for g in row.grades.values()):
        return "no_applicable_grade"
    if None in (row.model, row.clock, row.fixture_hash, row.records):
        return "missing_metadata"
    if row.goal != scene.goal:
        return "goal_mismatch"
    expected = scene.task_verdict(row.answer)
    if row.task_verdict != expected:
        if row.task_verdict is None:
            return "missing_task_verdict"
        if expected is None:
            return "unexpected_task_verdict"
        return "task_verdict_mismatch"
    return None


def compare_scenes(before: Path, after: Path, *, fail_on_regression: bool = False) -> dict:
    baseline, candidate = _read(before, "before"), _read(after, "after")
    regressions, improvements, unchanged, unpaired = [], [], [], []
    failures, new_failures, lost_grades = [], [], []
    for number, scene in enumerate(SCENES, 1):
        left, right = baseline.get(number), candidate.get(number)
        old, new = _failures(left), _failures(right)
        if old or new:
            failures.append({"scene": number, "before": old, "after": new})
        reasons = [
            f"{side}.{problem}"
            for side, row in (("before", left), ("after", right))
            if (problem := _problem(row, scene))
        ]
        if not reasons:
            assert left is not None and right is not None
            assert left.clock is not None and right.clock is not None
            for field in ("model", "fixture_hash", "records"):
                if getattr(left, field) != getattr(right, field):
                    reasons.append(f"{field}_mismatch")
            # 같은 순간이어도 현지 날짜와 시각이 다르면 같은 질문 조건이 아니다.
            if left.clock.isoformat() != right.clock.isoformat():
                reasons.append("clock_mismatch")
        if reasons:
            unpaired.append({"scene": number, "reasons": reasons})
            continue
        if fail_on_regression:
            assert left is not None and right is not None
            if added := [rule for rule in new if rule not in old]:
                new_failures.append({"scene": number, "rules": added})
            lost = sorted(
                rule
                for rule, grade in left.grades.items()
                if grade.verdict != "none" and right.grades[rule].verdict == "none"
            )
            if lost:
                lost_grades.append({"scene": number, "rules": lost})
        if new and not old:
            regressions.append(number)
        elif old and not new:
            improvements.append(number)
        else:
            unchanged.append(number)
    report = {
        "planned": len(SCENES),
        "paired": len(SCENES) - len(unpaired),
        "regressions": regressions,
        "improvements": improvements,
        "unchanged": unchanged,
        "failures": failures,
        "unpaired": unpaired,
    }
    if fail_on_regression:
        report |= {"new_failures": new_failures, "lost_grades": lost_grades}
    return report
