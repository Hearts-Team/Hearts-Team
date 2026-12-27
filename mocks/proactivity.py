"""같은 문제의 재안내와 버전별 알림 접수를 시험하는 메모리 대역."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from app.contracts.notification import PushNotification
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import (
    HandoffKey,
    HandoffReceipt,
    HandoffStatus,
    HoldReason,
    HoldState,
    HoldStatus,
    ProposalEvidence,
    StaleProblem,
)
from app.contracts.task import Scope


@dataclass
class _Problem:
    started_at: datetime
    since: datetime | None = None
    until: datetime | None = None
    hold: HoldState = "unknown"
    resolved: bool = False


class FakeProposalSupport:
    def __init__(self, *, now: Callable[[], datetime]):
        self._now = now
        self._proposals: dict[tuple[Scope, UUID], ProposalEvidence] = {}
        self._problems: dict[tuple[Scope, str], _Problem] = {}
        self.unavailable = False

    def add(self, scope: Scope, evidence: ProposalEvidence) -> None:
        """가상 제안 추가와 근거 갱신. 같은 ID의 문제나 제안 유형은 바꿀 수 없다."""
        key = scope, evidence.proposal.proposal_id
        previous = self._proposals.get(key)
        if previous and (
            previous.problem_ref != evidence.problem_ref
            or previous.proposal.kind != evidence.proposal.kind
        ):
            raise StaleProblem
        self._proposals[key] = evidence
        problem = self._problems.setdefault(
            (scope, evidence.problem_ref), _Problem(evidence.problem_started_at)
        )
        # 새 문자로 원래 문제의 시작을 늦추거나 보류·해결을 취소하지 않는다.
        problem.started_at = min(problem.started_at, evidence.problem_started_at)
        problem.since = evidence.history_complete_since
        problem.until = evidence.history_complete_until
        problem.resolved |= evidence.state == "resolved"
        if problem.hold not in ("accepted", "uncertain") or evidence.hold_state == "uncertain":
            problem.hold = evidence.hold_state

    async def inspect(self, scope: Scope, proposal_id: UUID) -> ProposalEvidence:
        if self.unavailable:
            raise ResourceReadError("unavailable")
        evidence = self._proposals.get((scope, proposal_id))
        if evidence is None:
            raise ResourceReadError("not_found")
        now = self._now()
        if now >= evidence.reference_until:
            raise ResourceReadError("incomplete")
        problem = self._problems[scope, evidence.problem_ref]
        state = evidence.state
        if problem.resolved:
            state = "resolved"
        elif state == "active" and now >= evidence.proposal.expires_at:
            state = "expired"
        hold = problem.hold
        if hold == "clear" and (
            problem.since is None
            or problem.until is None
            or not problem.since <= problem.started_at <= now < problem.until
        ):
            hold = "unknown"
        return evidence.model_copy(
            update={
                "state": state,
                "hold_state": hold,
                "problem_started_at": problem.started_at,
                "history_complete_since": problem.since,
                "history_complete_until": problem.until,
            }
        )

    async def hold(
        self, scope: Scope, proposal_id: UUID, problem_ref: str, reason: HoldReason
    ) -> HoldStatus:
        if reason not in ("accepted", "uncertain"):
            raise ValueError("유효한 재안내 보류 사유가 필요합니다.")
        evidence = self._proposals.get((scope, proposal_id))
        problem = self._problems.get((scope, problem_ref))
        if (
            evidence is None
            or evidence.problem_ref != problem_ref
            or self._now() >= evidence.reference_until
            or problem is None
            or problem.resolved
        ):
            return "stale"
        if problem.hold in (reason, "uncertain"):
            return "already_held"
        problem.hold = reason
        return "held"

    async def resolve(self, scope: Scope, proposal_id: UUID) -> None:
        evidence = self._proposals.get((scope, proposal_id))
        if evidence is None or self._now() >= evidence.reference_until:
            raise StaleProblem
        self._problems[scope, evidence.problem_ref].resolved = True


class FakeNotificationHandoff:
    """인계와 조회만 흉내 낸다. 기기에 알림을 전송하지 않는다."""

    def __init__(
        self, *, now: Callable[[], datetime], lookup_until: datetime, supports_updates: bool = False
    ):
        self._now = now
        self.lookup_until = lookup_until
        self.supports_updates = supports_updates
        self._entries: dict[tuple[Scope, HandoffKey], tuple[PushNotification, HandoffReceipt]] = {}
        self._attempts: dict[tuple[Scope, HandoffKey], int] = {}
        self.accepted: list[tuple[Scope, HandoffKey]] = []
        self.next_status: HandoffStatus = "accepted"
        self.lose_next_reply = False

    def _record(
        self, scope: Scope, push: PushNotification, key: HandoffKey, status: HandoffStatus
    ) -> HandoffReceipt:
        receipt = HandoffReceipt(key=key, status=status, lookup_until=self.lookup_until)
        self._entries[scope, key] = push, receipt
        if status == "accepted":
            self.accepted.append((scope, key))
        return receipt

    def settle(
        self,
        scope: Scope,
        key: HandoffKey,
        status: Literal["accepted", "not_accepted"],
        *,
        attempt: int,
    ) -> None:
        """키별 첫 시도는 1이다. 미접수 확정 후 다시 제출했을 때만 번호가 증가한다."""
        entry = self._entries.get((scope, key))
        if entry is None or status not in ("accepted", "not_accepted"):
            raise ValueError("기존 인계와 확정된 접수 상태가 필요합니다.")
        if type(attempt) is not int or self._attempts[scope, key] != attempt:
            raise ValueError("현재 인계 시도와 일치하지 않습니다.")
        push, receipt = entry
        if receipt.status == status:
            return
        if receipt.status != "unknown":
            raise ValueError("이미 확인된 인계 상태를 변경할 수 없습니다.")
        self._record(scope, push, key, status)

    async def submit(
        self, scope: Scope, push: PushNotification, *, result_version: int | None
    ) -> HandoffReceipt:
        key = HandoffKey(
            kind=push.kind, reference_id=push.reference_id, result_version=result_version
        )
        previous = self._entries.get((scope, key))
        now = self._now()
        if now >= self.lookup_until:
            return HandoffReceipt(key=key, status="unknown", lookup_until=self.lookup_until)
        if previous:
            original, receipt = previous
            if original != push:
                return HandoffReceipt(key=key, status="rejected", lookup_until=self.lookup_until)
            if receipt.status != "not_accepted":
                return receipt
        status = "rejected" if now >= push.expires_at else self.next_status
        receipt = self._record(scope, push, key, status)
        self._attempts[scope, key] = self._attempts.get((scope, key), 0) + 1
        self.next_status = "accepted"
        if self.lose_next_reply:
            self.lose_next_reply = False
            raise TimeoutError
        return receipt

    async def lookup(self, scope: Scope, key: HandoffKey) -> HandoffReceipt:
        entry = self._entries.get((scope, key))
        if entry and self._now() < self.lookup_until:
            return entry[1]
        return HandoffReceipt(key=key, status="unknown", lookup_until=self.lookup_until)
