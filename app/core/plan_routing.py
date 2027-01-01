"""읽기 계획 한 건에 대한 혼합 모델 선택. 배정·접수·송신·예약은 수행하지 않는다."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from .config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole

POLICY_VERSION = "hybrid.v1"

type Ref = Annotated[str, StringConstraints(pattern=r"\S")]
type Version = Annotated[int, Field(gt=0)]
type Purpose = Literal["initial_read", "dependent_plan", "required_plan"]


class _Record(BaseModel):
    model_config = ConfigDict(
        strict=True, frozen=True, extra="forbid", revalidate_instances="always"
    )


class Execution(_Record):
    """Runtime이 발급한 티켓의 식별 부분. 세대는 비교만 한다."""

    run_id: UUID
    job_id: UUID
    generation: int
    claim_id: UUID
    kind: Literal["think", "read", "change", "verify"]


class Position(_Record):
    scope: Ref
    run_id: UUID
    goal: Ref
    basis_version: Version
    decision_slot: Ref


class PlanCall(_Record):
    position: Position
    model_call_id: Ref
    input_ref: Ref
    input_version: Version


class Registration(_Record):
    """Gateway 등록부에서 확정한 목적과 실제 경로. 요청자가 제출하는 필드가 아니다."""

    purpose: Purpose
    role: ModelRole
    model_id: Ref
    registration_version: Version
    input_schema_version: Version
    output_schema_version: Version
    receiver_version: Version

    def matches(self, purpose: Purpose, role: ModelRole, model_id: str) -> bool:
        version = 2 if purpose == "initial_read" else 1
        return (
            self.purpose == purpose
            and self.role == role
            and self.model_id == model_id
            and self.registration_version
            == self.input_schema_version
            == self.output_schema_version
            == self.receiver_version
            == version
        )


class Origin(_Record):
    """원 수신 기록의 식별자. 모델 출력이나 요청 원문은 받지 않는다."""

    call: PlanCall
    attempt_id: Ref
    result_version: Version
    registration: Registration


class Review(_Record):
    """수신부가 v2 전체를 검증하고 원 계획에 묶은 값. targets는 서버 내부 참조다."""

    origin: Origin
    destination: Position
    code: Literal["none", "dependent_constraints"]
    targets: tuple[Ref, ...]


class Evidence(_Record):
    """한 판단 위치에 대해 서버가 조회한 불변 자료. 확인 불가는 None으로 전달한다."""

    policy_version: Ref
    purpose: Purpose
    call: PlanCall
    execution: Execution
    current_execution: Execution | None
    current_position: Position | None
    deadline: AwareDatetime

    # confirmed는 등록 한 건, missing은 명시적인 미등록, unknown은 중복·조회 불명이다.
    registration_state: Literal["confirmed", "missing", "unknown"]
    registration: Registration | None
    authorized: bool | None
    input_allowed: bool | None
    provider_allowed: bool | None
    capacity_available: bool | None
    cost_available: bool | None
    escalation_available: bool | None
    slot: Literal["free", "assigned", "alternative", "consumed", "unknown"]
    need: Literal[
        "first_plan",
        "deep_plan",
        "complete",
        "local",
        "ask",
        "verify",
        "cancelled",
        "repair",
        "resume",
        "alternative",
        "provider_failure",
        "unknown",
    ]

    # 독립적으로 심층 계획이 필요하다고 판정한 Runtime의 근거와 대조한다.
    unresolved: frozenset[Ref] | None = None
    review: Review | None = None
    current_origin: Origin | None = None
    review_state: Literal["ready", "absent", "invalid", "consumed", "unknown"] = "absent"


@dataclass(frozen=True, slots=True)
class Decision:
    action: Literal["select", "hold", "deny"]
    reason: str
    model_id: str | None = None
    policy_version: str = POLICY_VERSION


def _review_matches(e: Evidence) -> bool:
    review = e.review
    if review is None or review.code != "dependent_constraints":
        return False
    source = review.origin.call
    prior, next_step = source.position, e.call.position
    return (
        review.origin.registration.matches("initial_read", ModelRole.AGENT, LUNA_MODEL_ID)
        and review.destination == next_step
        and prior.scope == next_step.scope
        and prior.run_id == next_step.run_id
        and prior.goal == next_step.goal
        and prior.decision_slot != next_step.decision_slot
        and source.model_call_id != e.call.model_call_id
        and len(review.targets) >= 2
        and len(review.targets) == len(set(review.targets))
        and (e.unresolved is None or e.unresolved == frozenset(review.targets))
    )


def evaluate(e: Evidence, *, now: datetime) -> Decision:
    """확인된 금지를 먼저 적용한다. 미확인 항목이 하나라도 남으면 경로를 내주지 않는다."""
    first = e.purpose == "initial_read"
    role = ModelRole.AGENT if first else ModelRole.REASON
    model = LUNA_MODEL_ID if first else OPENAI_MODEL_ID
    if e.policy_version != POLICY_VERSION:
        return Decision("deny", "wrong_policy")
    if e.execution.kind != "think" or e.execution.run_id != e.call.position.run_id:
        return Decision("deny", "wrong_execution")
    if e.current_execution is not None and e.execution != e.current_execution:
        return Decision("deny", "stale_execution")
    if e.current_position is not None and e.current_position != e.call.position:
        return Decision("deny", "stale_position")
    # 같은 지역 시각이 두 번 오는 날에도 실제 경과한 시간으로 마감을 대조한다.
    instant = now.astimezone(UTC) if now.utcoffset() is not None else None
    if instant is not None and instant >= e.deadline.astimezone(UTC):
        return Decision("deny", "expired")
    if e.registration_state == "missing":
        return Decision("deny", "unregistered")
    if e.registration is not None and not e.registration.matches(e.purpose, role, model):
        return Decision("deny", "registration_mismatch")
    if e.slot not in ("free", "unknown"):
        return Decision("deny", "slot_taken")
    expected = "first_plan" if first else "deep_plan"
    if e.need not in (expected, "ask", "verify", "unknown"):
        return Decision("deny", "ineligible")

    checks = {
        "authorization": e.authorized,
        "input": e.input_allowed,
        "provider": e.provider_allowed,
        "capacity": e.capacity_available,
        "cost": e.cost_available,
    }
    if not first:
        checks["escalation"] = e.escalation_available
    for reason, allowed in checks.items():
        if allowed is False:
            return Decision("deny", reason)

    if e.purpose == "dependent_plan":
        if e.unresolved is not None and not e.unresolved:
            return Decision("deny", "no_remaining_targets")
        if e.review_state in ("absent", "invalid", "consumed"):
            return Decision("deny", "review_unusable")
        if e.review is not None:
            if not _review_matches(e):
                return Decision("deny", "review_mismatch")
            if e.current_origin is not None and e.review.origin != e.current_origin:
                return Decision("deny", "stale_origin")
    elif e.review_state != "absent" or e.review is not None or e.current_origin is not None:
        # 등록으로 강제한 심층 판단과 최초 판단은 Luna 제안을 근거로 삼지 않는다.
        return Decision("deny", "unexpected_review")

    if instant is None:
        return Decision("hold", "time_unknown")
    if e.current_execution is None or e.current_position is None:
        return Decision("hold", "runtime_unknown")
    if e.registration_state != "confirmed" or e.registration is None:
        return Decision("hold", "registration_unknown")
    if e.slot == "unknown":
        return Decision("hold", "inspect_original")
    if e.need in ("ask", "verify", "unknown"):
        return Decision("hold", e.need)
    for reason, allowed in checks.items():
        if allowed is None:
            return Decision("hold", reason)
    if e.purpose == "dependent_plan":
        if e.unresolved is None:
            return Decision("hold", "targets_unknown")
        if e.review_state != "ready" or e.review is None or e.current_origin is None:
            return Decision("hold", "review_unknown")
    return Decision("select", e.purpose, model)
