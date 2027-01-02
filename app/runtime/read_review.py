"""읽기 결과에 대한 원 Runtime의 판단. 모델·도구를 호출하거나 실행권을 부여하지 않는다."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from .read_decision import Basis


class ReadCause(StrEnum):
    MET = "met"
    EXCLUDED = "excluded"
    NO_MATCH = "no_match"
    READ_FAILED = "read_failed"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    RESULT_UNKNOWN = "result_unknown"
    VALIDATION_FAILED = "validation_failed"
    CONDITION_UNKNOWN = "condition_unknown"
    PREREQUISITE = "prerequisite"
    INVALID_INPUT = "invalid_input"
    DUPLICATE = "duplicate"
    OMITTED = "omitted"
    UNSUPPORTED = "unsupported"
    STALE = "stale"
    SCOPE_CHANGED = "scope_changed"
    LIMIT = "limit"
    NO_PROGRESS = "no_progress"
    DEADLINE = "deadline"
    COST_UNKNOWN = "cost_unknown"
    INVALID_PLAN = "invalid_plan"
    NO_ALTERNATIVE = "no_alternative"
    MODEL_STOPPED = "model_stopped"
    CANCELLED = "cancelled"


# 다른 경로로 보완할 수 있다고 기능 모듈이 명시한 경우에만 검토한다.
REPLANNABLE = frozenset(
    {ReadCause.NO_MATCH, ReadCause.READ_FAILED, ReadCause.INSUFFICIENT_EVIDENCE}
)


@dataclass(frozen=True)
class ConflictingEvidence:
    """등록된 검증자가 정상 조회한 출처들의 값이 서로 다름을 확인했다."""


@dataclass(frozen=True)
class NoMatch:
    """정상 조회의 검증자가 조건에 맞는 결과가 없음을 확인했다."""


@dataclass(frozen=True)
class ReplanReview:
    """동일 실행의 항목 참조만 보유하는 내부 판단이다. 닫힌 실행을 다시 열지 않는다."""

    action: Literal["complete", "wait", "verify", "replan", "stop"]
    basis: Basis | None
    targets: tuple[str, ...] = ()
    blocker: ReadCause | None = None


def review_reads(
    basis: Basis,
    causes: Mapping[str, ReadCause],
    alternatives: Mapping[str, tuple[ReadCause, ...]],
    *,
    budget_available: bool,
    stopped: ReadCause | None,
) -> ReplanReview:
    """항목 순서로 판단한다. 도구의 도착 순서, 모델 문장과 오류 본문은 사용하지 않는다."""
    if stopped is not None:
        return ReplanReview("stop", basis, blocker=stopped)
    if not causes:
        return ReplanReview("stop", basis, blocker=ReadCause.INVALID_PLAN)
    if all(c in (ReadCause.MET, ReadCause.EXCLUDED) for c in causes.values()):
        return ReplanReview("complete", basis)
    # 결과 불명을 실패로 간주해 다른 경로로 넘어가지 않는다.
    unknown = tuple(ref for ref, c in causes.items() if c == ReadCause.RESULT_UNKNOWN)
    if unknown:
        return ReplanReview("verify", basis, unknown)
    targets = tuple(
        ref
        for ref, cause in causes.items()
        if cause in REPLANNABLE and cause in alternatives.get(ref, ())
    )
    if not targets:
        blocker = ReadCause.NO_PROGRESS if ReadCause.NO_PROGRESS in causes.values() else None
        return ReplanReview("stop", basis, blocker=blocker)
    if not budget_available:
        return ReplanReview("stop", basis, blocker=ReadCause.LIMIT)
    return ReplanReview("replan", basis, targets)
