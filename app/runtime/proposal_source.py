"""저장된 제안과 제공자가 보장하는 원인·이력을 대조한다. 제안 문장은 해석하지 않는다."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.contracts import Scope
from app.contracts.booking import TargetQuery
from app.contracts.interfaces import BookingCalendar, BookingResources, ProposalSupport
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HoldReason, HoldStatus, ProposalEvidence, StaleProblem
from app.proactivity import reasoning
from app.proactivity.store import Store, StoredProposal

from .checks import CheckLimits, overlaps


class ResolvedProblem(StaleProblem):
    """제안 해소가 기록됐거나 기존 충돌이 더 이상 존재하지 않는다."""


@dataclass(frozen=True, kw_only=True)
class StoredProposalSource:
    """서버가 지정한 확인 범위에서 ProposalSupport를 제공한다.

    Store에는 원인 이벤트의 ID만 있다. 원본·근거 버전·문제 이력·재안내 보류는
    같은 소유 범위와 제안 ID로 조회할 수 있는 별도 제공자가 필요하다.
    """

    store: Store
    evidence: ProposalSupport
    resources: BookingResources
    calendar: BookingCalendar
    limits: CheckLimits
    now: Callable[[], datetime]

    async def _stored(self, scope: Scope, proposal_id: UUID) -> StoredProposal:
        try:
            saved = await asyncio.to_thread(self.store.get_proposal, scope, proposal_id)
        except SQLAlchemyError:
            raise ResourceReadError("unavailable") from None
        except ValueError:
            raise ResourceReadError("incomplete") from None
        if saved is None or saved.proposal.proposal_id != proposal_id:
            raise ResourceReadError("not_found")
        if saved.conflict and scope.account_id not in (None, saved.conflict.account_id):
            raise ResourceReadError("not_found")
        if saved.resolved_at is not None:
            raise ResolvedProblem
        if saved.proposal.kind == "schedule_conflict":
            if saved.conflict is None or saved.deadline is not None:
                raise ResourceReadError("incomplete")
        elif saved.deadline is None or saved.conflict is not None:
            raise ResourceReadError("incomplete")
        return saved

    async def _basis(self, scope: Scope, saved: StoredProposal) -> ProposalEvidence:
        basis = await self.evidence.inspect(scope, saved.proposal.proposal_id)
        source = basis.source
        if basis.state == "resolved":
            raise ResolvedProblem
        if basis.state == "superseded" or basis.proposal != saved.proposal:
            raise StaleProblem
        now = self.now()
        if (
            source is None
            or not basis.problem_started_at <= source.occurred_at <= now
            or source.occurred_at >= saved.proposal.expires_at
            or now >= basis.reference_until
        ):
            raise ResourceReadError("incomplete")
        if (
            source.event_id != saved.event_id
            or basis.conflict != saved.conflict
            or (saved.deadline is not None and source.facts.deadline != saved.deadline)
        ):
            raise StaleProblem
        return basis

    async def inspect(self, scope: Scope, proposal_id: UUID) -> ProposalEvidence:
        return await self._inspect(scope, proposal_id, reference=False)

    async def inspect_reference(self, scope: Scope, proposal_id: UUID) -> ProposalEvidence:
        """이미 승인한 일정 반영용 원본 조회. 제안 접수 기한만 별도로 취급한다."""
        return await self._inspect(scope, proposal_id, reference=True)

    async def _inspect(
        self, scope: Scope, proposal_id: UUID, *, reference: bool
    ) -> ProposalEvidence:
        saved = await self._stored(scope, proposal_id)
        if reference and saved.conflict is None:
            raise StaleProblem
        if not reference and self.now() >= saved.proposal.expires_at:
            raise StaleProblem
        key = saved.conflict.account_id if saved.conflict else scope.account_id
        accounts = await self.resources.list_accounts(scope.model_copy(update={"account_id": key}))
        linked = [a.account_id for a in accounts if key is None or a.account_id == key]
        if not linked:
            raise ResourceReadError("not_found")
        if len(linked) != len(set(linked)):
            raise ResourceReadError("incomplete")

        basis = await self._basis(scope, saved)
        if basis.state != "active" and not (
            reference and basis.state == "expired" and self.now() >= saved.proposal.expires_at
        ):
            raise StaleProblem
        resolved = False
        if saved.deadline is None:
            resolved = not await self._has_conflict(scope, basis, reference=reference)
            if await self._basis(scope, saved) != basis:
                raise StaleProblem
        if await self._stored(scope, proposal_id) != saved or (
            not reference and self.now() >= saved.proposal.expires_at
        ):
            raise StaleProblem
        # 조회 중에 원인이나 저장한 제안이 바뀌었다면 해소 판정도 적용하지 않는다.
        if resolved:
            raise ResolvedProblem
        if saved.deadline is not None:
            # find의 마감 판정만 사용한다. 계정을 고르기 전에 일정 목록을 임의로 만들지 않는다.
            deadline = saved.deadline
            if not reasoning._near_from(deadline) <= self.now() < deadline:
                raise StaleProblem
        return basis

    async def _has_conflict(
        self, scope: Scope, basis: ProposalEvidence, *, reference: bool
    ) -> bool:
        if basis.conflict is None or basis.source is None:
            raise ResourceReadError("incomplete")
        conflict = basis.conflict
        facts = basis.source.facts
        period = self.limits.original_period
        if not period or not facts.starts_at or not period.start <= facts.starts_at < period.end:
            raise ResourceReadError("incomplete")
        selected = scope.model_copy(update={"account_id": conflict.account_id})
        data = await self.calendar.list_events(selected, period)
        now = self.now()
        if (
            data.account_id != conflict.account_id
            or data.period != period
            or not self.limits.synced_since <= data.synced_at <= now
            or any(not overlaps(event.window, period) for event in data.events)
            or len({event.event_id for event in data.events}) != len(data.events)
        ):
            raise ResourceReadError("incomplete")
        if facts.starts_at <= now:
            # find는 시작한 예약을 제외한다. 겹침이 사라졌다는 증거는 아니다.
            raise StaleProblem
        original = next((e for e in data.events if e.event_id == conflict.event_id), None)
        findings = reasoning.find(facts, data, now)
        if not findings.covered:
            raise ResourceReadError("incomplete")
        if original is None:
            return False
        match = next(
            (item for item in findings.overlaps if item.conflict.event_id == original.event_id),
            None,
        )
        if match is None:
            # 이름이 예약과 비슷하면 find가 원래 회의까지 예약으로 분류해 제외할 수 있다.
            # 시작 시각이 같은 원본과 여전히 겹치면 해결로 확정하지 않는다.
            if any(
                event.window.start == facts.starts_at and overlaps(event.window, original.window)
                for event in data.events
            ):
                raise StaleProblem
            return False
        if original.revision != conflict.revision:
            raise StaleProblem
        if match.doubts:
            # 같은 시각의 일정만으로 예약을 식별하지 않는다. 원본 제공자가 동일 계정에서
            # 기존 예약의 부재를 확인한 경우에만 읽기 전용 확인을 계속할 수 있다.
            if (
                reference
                or match.doubts != (reasoning.Doubt.SAME,)
                or original.window.start != facts.starts_at
            ):
                raise ResourceReadError("incomplete")
            target = await self.resources.inspect_target(
                selected, TargetQuery(resource_id=basis.source.resource_id)
            )
            if target.status != "missing" or not target.checked_at <= self.now() < min(
                target.valid_until, facts.starts_at
            ):
                raise ResourceReadError("incomplete")
        return True

    async def hold(
        self, scope: Scope, proposal_id: UUID, problem_ref: str, reason: HoldReason
    ) -> HoldStatus:
        # 접수 응답이 늦을 수 있어 신규 접수 기한과 can_start는 여기서 다시 검사하지 않는다.
        try:
            saved = await self._stored(scope, proposal_id)
            basis = await self._basis(scope, saved)
            if basis.problem_ref != problem_ref or await self._stored(scope, proposal_id) != saved:
                return "stale"
        except StaleProblem:
            return "stale"
        except ResourceReadError as exc:
            if exc.code == "not_found":
                return "stale"
            raise
        return await self.evidence.hold(scope, proposal_id, problem_ref, reason)
