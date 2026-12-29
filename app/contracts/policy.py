"""서버 내부에서 한 동작의 정책을 판단할 때 쓰는 참조와 검사 결과."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from ._base import Contract
from .approval import ApprovalStatus
from .task import Scope

Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
Version = Annotated[int, Field(ge=1)]
Phase = Literal["read", "prepare", "send", "change", "store", "disclose", "decide", "stop"]
Authority = Literal["current", "original", "independent", "control"]
Check = Literal[
    "active",
    "credential",
    "delegation",
    "command",
    "source",
    "restriction",
    "recipient",
    "quota",
    "dlp",
    "combination",
    "input",
    "output",
    "isolation",
    "previous_attempt",
    "audit",
    "control",
]
Outcome = Literal["DENY", "HOLD", "WAIT_APPROVAL", "ALLOW"]


class PolicyRecord(Contract, frozen=True, strict=True, hide_input_in_errors=True):
    """인증한 서버가 구성한다. 사용자 요청·모델 출력이나 저장된 판정을 입력에 쓰지 않는다."""


class Route(PolicyRecord):
    action: Code
    phase: Phase
    purpose: Code
    destination: Code


class Versions(PolicyRecord):
    rule: Version
    contract: Version
    source: Version
    grant: Version | None = None
    # 같은 값이라도 삭제·철회·정정 등이 있었다면 이전 근거와 구분한다.
    restriction: Annotated[int, Field(ge=0)] | None = None


class PolicyAction(PolicyRecord):
    """실제 동작과 대조할 고정 대상. 외부 동작은 업무·회차에 묶인 작업과 최종본을 쓴다."""

    route: Route
    scope: Scope
    target_id: UUID
    versions: Versions
    authority: Authority
    credential_ref: UUID | None = None
    operation_id: UUID | None = None
    final_ref: UUID | None = None
    expires_at: AwareDatetime | None = None


class Finding(PolicyRecord):
    check: Check
    state: Literal["verified", "blocked", "unknown"]
    expires_at: AwareDatetime | None = None


class DecisionProof(PolicyRecord):
    """승인 저장소에서 읽은 원래 결정. ID만으로는 유효한 승인이 될 수 없다."""

    approval_id: UUID
    action: PolicyAction
    status: ApprovalStatus
    source: Literal["user", "ai_review", "rule"]
    expires_at: AwareDatetime


class PolicyContext(PolicyRecord):
    now: AwareDatetime
    actor: Scope | None
    role: Code | None
    permission: Code | None
    checked_action: PolicyAction | None
    findings: tuple[Finding, ...]
    mode: Literal["read_only", "direct", "review", "automatic"] | None = None
    expected_approval_id: UUID | None = None
    approval: DecisionProof | None = None


class PolicyDecision(PolicyRecord):
    """한 단계의 내부 판정. 사용자에게는 안내 코드만 전달한다."""

    outcome: Outcome
    reason: Code
    notice: Literal["unavailable", "check_pending", "confirm", "ok"]
    target_id: UUID
    operation_id: UUID | None
    phase: Phase
    rule_id: Code | None
    rule_version: Version | None
    versions: Versions
    valid_until: AwareDatetime | None
    final_ref: UUID | None
