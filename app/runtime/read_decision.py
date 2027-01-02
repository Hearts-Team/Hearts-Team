"""단일 Run에서 검증된 조회 근거로 다음 행동 하나를 제안한다. I/O와 실행권은 없다."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Basis:
    run_id: str
    step_no: int
    run_version: int
    job_id: str
    generation: int


@dataclass(frozen=True)
class ReadSnapshot:
    """Runtime이 검증한 고정 범위의 조회만 받는다. 값과 원래 도구 인자는 밖에 둔다."""

    basis: Basis
    required: tuple[str, ...]
    verified: tuple[str, ...]
    unavailable: tuple[str, ...]
    requested: tuple[str, ...]
    model_available: bool
    blocked: bool = False
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class Proposal:
    basis: Basis
    kind: Literal["model", "read", "finish"]
    target_ref: str
    reason: Literal[
        "model_needed",
        "fact_missing",
        "verified",
        "partial",
        "no_progress",
        "unconfirmed",
        "limit_reached",
    ]
    evidence_refs: tuple[str, ...]
    schema: Literal["agent.decision.output.v1"] = "agent.decision.output.v1"


def decide(snapshot: ReadSnapshot) -> Proposal:
    """남은 증거가 없을 때만 종료한다. 한도보다 이미 확인한 결과가 우선한다."""
    required = set(snapshot.required)
    closed = (*snapshot.verified, *snapshot.unavailable, *snapshot.excluded)
    if (
        not required
        or len(required) != len(snapshot.required)
        or len(set(closed)) != len(closed)
        or not set(closed) <= required
        or (snapshot.excluded and not snapshot.verified)
        or not set(snapshot.requested) <= required
        or len(set(snapshot.requested)) != len(snapshot.requested)
    ):
        raise ValueError("조회 목표와 관찰 근거가 일치하지 않습니다.")

    basis = snapshot.basis
    remaining = required.difference(closed)
    selected = tuple(ref for ref in snapshot.requested if ref in remaining)
    if remaining and not snapshot.blocked:
        if selected:
            return Proposal(basis, "read", "batch", "fact_missing", selected)
        if not snapshot.requested and snapshot.model_available:
            return Proposal(basis, "model", "selection", "model_needed", closed)

    if not remaining and not snapshot.unavailable:
        reason = "verified"
    elif snapshot.verified:
        reason = "partial"
    elif snapshot.unavailable:
        reason = "unconfirmed"
    elif not snapshot.model_available and not snapshot.blocked and not snapshot.requested:
        reason = "limit_reached"
    else:
        reason = "no_progress"
    return Proposal(basis, "finish", "goal", reason, ("goal", *closed))
