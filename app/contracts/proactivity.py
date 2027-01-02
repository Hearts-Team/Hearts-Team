"""선제 제안의 원래 근거와 승인·결과 알림의 서버 간 접수 기록."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from ._base import Contract, NonBlank
from .notification import NotificationFacts, Proposal
from .operations import Positive

HoldReason = Literal["accepted", "uncertain"]
HoldState = Literal["clear", "unknown", HoldReason]
HoldStatus = Literal["held", "already_held", "stale"]
HandoffStatus = Literal["accepted", "not_accepted", "unknown", "rejected"]


class StaleProblem(Exception):
    """원래 문제와의 연결이 사라져 해결 처리를 적용할 수 없다."""


class ResourceChangeProposal(Contract, frozen=True):
    """서버가 원본의 변화를 알릴 때 쓴다. 기존 앱의 Proposal은 그대로 둔다."""

    proposal_id: UUID
    kind: Literal["resource_changed"]
    message: NonBlank = Field(max_length=300)
    expires_at: AwareDatetime


class ProposalSource(Contract, frozen=True):
    event_id: UUID
    resource_id: NonBlank
    revision: NonBlank
    source: NonBlank
    occurred_at: AwareDatetime
    facts: NotificationFacts


class ConflictRef(Contract, frozen=True):
    """예약과 겹친 일정의 참조. 변경할 일정은 별도로 확인한다."""

    account_id: UUID
    event_id: NonBlank
    revision: NonBlank


class ProposalEvidence(Contract, frozen=True):
    proposal: Proposal | ResourceChangeProposal = Field(discriminator="kind")
    state: Literal["active", "resolved", "expired", "superseded"]
    problem_ref: NonBlank
    problem_started_at: AwareDatetime
    basis_revision: NonBlank
    hold_state: HoldState
    source: ProposalSource | None = None
    conflict: ConflictRef | None = None
    reoffer_until: AwareDatetime
    reference_until: AwareDatetime
    history_complete_since: AwareDatetime | None = None
    history_complete_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        start, end = self.history_complete_since, self.history_complete_until
        if (start is None) != (end is None) or (start is not None and end <= start):
            raise ValueError("이력 보장 구간은 비우거나 시작과 끝을 순서대로 지정하세요.")
        kind = self.proposal.kind
        if kind != "schedule_conflict" and self.conflict is not None:
            raise ValueError("일정 충돌 제안에만 충돌 일정을 넣을 수 있습니다.")
        if kind == "resource_changed" and self.source:
            facts = self.source.facts
            if facts.starts_at is not None or facts.deadline is not None:
                raise ValueError("시작 시각이나 마감이 있는 근거는 해당 제안으로 확인하세요.")
        if self.source and self.problem_started_at > self.source.occurred_at:
            raise ValueError("원래 문제의 시작은 원인 이벤트보다 늦을 수 없습니다.")
        if self.state == "active":
            if self.hold_state == "clear" and start is None:
                raise ValueError("보장된 이력 없이 재안내가 가능하다고 판단할 수 없습니다.")
            if self.hold_state == "clear" and start > self.problem_started_at:
                # 재안내 문자 직전의 이력만으로는 최초 요청임을 증명할 수 없다.
                object.__setattr__(self, "hold_state", "unknown")
            if self.source is None:
                raise ValueError("활성 제안에는 원인 이벤트가 필요합니다.")
            if kind == "schedule_conflict":
                if self.source.facts.starts_at is None or self.conflict is None:
                    raise ValueError("예약 시작 시각과 충돌한 일정이 필요합니다.")
            elif kind == "deadline_approaching" and self.source.facts.deadline is None:
                raise ValueError("마감 시각이 필요합니다.")
        return self

    def can_start(self, now: datetime) -> bool:
        """신규 접수용 검사. 이미 접수된 실행의 재검사에는 사용하지 않는다."""
        return (
            self.state == "active"
            and self.hold_state == "clear"
            and self.source is not None
            and self.history_complete_since is not None
            and self.history_complete_until is not None
            and self.history_complete_since
            <= self.problem_started_at
            <= self.source.occurred_at
            <= now
            and now
            < min(self.history_complete_until, self.proposal.expires_at, self.reference_until)
        )


class HandoffKey(Contract, frozen=True):
    kind: Literal["approval", "result"]
    reference_id: UUID
    result_version: Positive | None = None

    @model_validator(mode="after")
    def check_version(self) -> Self:
        if (self.kind == "result") != (self.result_version is not None):
            raise ValueError("결과 알림에만 양의 정수 버전이 필요합니다.")
        return self


class HandoffReceipt(Contract, frozen=True):
    key: HandoffKey
    status: HandoffStatus
    lookup_until: AwareDatetime
