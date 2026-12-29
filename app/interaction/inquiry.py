"""승인 화면과 실제 발신을 같은 소유자의 일정 버전·수신처·희망 구간에 고정한다."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid5

from app.contracts import Action, CalendarSnapshot, Scope, TimeWindow
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    DialDestination,
    DurationEvidence,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
    TargetRefs,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda, as_event
from app.proactivity.booking_store import Receipt
from app.runtime.checks import CheckLimits, overlaps

from .phone import CALL_WAIT_SECONDS


class InquiryResources:
    def __init__(
        self,
        agenda: Agenda,
        owner: Scope,
        receipt: Receipt,
        expires: datetime,
        conflict_id: str | None,
        conflict_revision: str | None,
        now: Callable[[], datetime],
    ):
        self.agenda = agenda
        self.owner = owner
        self.receipt = receipt
        self.conflict_id = conflict_id
        self.conflict_revision = conflict_revision
        self.now = now
        self.account = AccountChoice(
            account_id=agenda.account, label="Hearts 일정", writable_fields=()
        )
        self.selected = owner.model_copy(update={"account_id": agenda.account})
        period = receipt.periods.original
        slots = receipt.periods.windows
        until = min(expires, slots[0].start)
        self.limits = CheckLimits(
            purpose="reschedule" if period else "book",
            windows=slots,
            disclosures=(),
            dial_before=until,
            confirm_before=until,
            synced_since=receipt.occurred_at,
            original_period=period,
        )
        self.periods = slots + ((period,) if period else ())
        self.resource_id = str(receipt.calendar_id)
        self.refs = TargetRefs(
            branch_ref=str(uuid5(agenda.account, self.resource_id)),
            service_ref=self.resource_id,
            contact_ref=str(uuid5(receipt.event_id, str(receipt.revision))),
            target_ref=self.resource_id if period else None,
            booking_ref=self.resource_id if period else None,
            account_id=agenda.account if period else None,
            event_id=self.resource_id if period else None,
        )
        self.confirm = False
        self.duration: DurationEvidence | None = None
        self._approved: set[UUID] = set()
        self._stamp = None
        self._synced_at = now()

    def allow_confirm(self) -> None:
        """확정 전화를 허용한 번호에만 쓴다. 한도를 승인안에 고정하기 전에 한 번 부른다."""
        self.confirm = True
        # 마감 직전에 건 전화도 통화하는 동안 확정될 수 있다. 통화할 시간만큼만 뒤로 둔다.
        until = self.limits.dial_before + timedelta(seconds=CALL_WAIT_SECONDS)
        self.limits = self.limits.model_copy(update={"confirm_before": until})
        if period := self.limits.original_period:
            minutes, rest = divmod(period.end - period.start, timedelta(minutes=1))
            if not rest:
                # 본인이 등록한 예약의 길이다. 새 시간에도 쓴다는 것은 승인 화면에 분으로 적어
                # 사용자가 정한다. 분으로 나누어지지 않으면 확정을 제안하지 않는다.
                self.duration = DurationEvidence(
                    minutes=minutes,
                    source="booking",
                    applies_to_new_slot=True,
                    source_ref=self.resource_id,
                )

    async def _current(self):
        item, events = await self.agenda.context(self.receipt.calendar_id, self.periods)
        if (
            item.revision != self.receipt.revision
            or not item.inquiry
            or (
                item.window != self.limits.original_period
                or not all(w in item.inquiry.windows for w in self.limits.windows)
            )
        ):
            raise ResourceReadError("revoked")
        # 매번 DB를 읽되 모든 구간의 버전 집합이 같을 때만 같은 동기화 시각을 쓴다.
        stamp = tuple((e.event_id, e.revision) for e in events)
        if stamp != self._stamp:
            self._stamp, self._synced_at = stamp, self.now()
        return item, events

    async def current(self) -> bool:
        """변경·삭제한 원본과 해소된 충돌을 이전 제안으로 계속 보여주지 않는다."""
        try:
            item, events = await self._current()
        except ResourceReadError as exc:
            if exc.code in ("not_found", "revoked"):
                return False
            raise
        return self._can_inquire(item, events)

    def _can_inquire(self, item, events) -> bool:
        if self.now() >= self.limits.dial_before or any(
            overlaps(event.window, slot) for event in events for slot in self.limits.windows
        ):
            return False
        return item.window is None or any(
            event.event_id == self.conflict_id
            and event.revision == self.conflict_revision
            and overlaps(event.window, item.window)
            for event in events
        )

    async def list_accounts(self, scope: Scope) -> list[AccountChoice]:
        if scope not in (self.owner, self.selected):
            raise ResourceReadError("not_found")
        return [self.account]

    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        if scope != self.selected or period not in self.periods:
            raise ResourceReadError("not_found")
        _, events = await self._current()
        return CalendarSnapshot(
            account_id=self.agenda.account,
            period=period,
            synced_at=self._synced_at,
            events=tuple(e for e in events if overlaps(period, e.window)),
        )

    async def inspect_target(self, scope: Scope, query: TargetQuery) -> TargetInspection:
        if (
            scope not in (self.owner, self.selected)
            or query.resource_id != self.resource_id
            or query.candidate_event_id not in (None, self.refs.event_id)
            or self.refs.account_id not in (None, scope.account_id)
        ):
            raise ResourceReadError("not_found")
        if query.previous and query.previous != self.refs:
            raise ResourceReadError("revoked")
        item, _ = await self._current()
        checked = self.now()
        if checked >= self.limits.dial_before:
            raise ResourceReadError("revoked")
        target = TargetCandidate(
            refs=self.refs,
            destination=f"{item.inquiry.destination} · 끝 {item.inquiry.phone_number[-4:]}",
            relation="same" if query.previous else "first",
            event=as_event(item) if item.window else None,
            writable_fields=(),
            duration=self.duration,
        )
        return TargetInspection(
            status="unique",
            candidates=(target,),
            checked_at=checked,
            valid_until=self.limits.dial_before,
        )

    def authorize(self, action: Action, resource_id: str, target: TargetCandidate) -> bool:
        call = ApprovedCall.model_validate(action.arguments)
        req = call.requirements
        if (
            action.scope != self.owner
            or action.tool_name != "propose_booking"
            or resource_id != self.resource_id
            or target.refs != self.refs
            or (
                req.mode != "inquire_only"
                and not (self.confirm and req.confirm_before == self.limits.confirm_before)
            )
            or call.disclosures
            or not target.matches_call(req)
            or req.windows != self.limits.windows
            or req.dial_before != self.limits.dial_before
            or self.now() >= self.limits.dial_before
            or action.operation_id in self._approved
        ):
            return False
        self._approved.add(action.operation_id)
        return True

    async def resolve_contact(
        self, scope: Scope, branch_ref: str, contact_ref: str, operation_id: UUID
    ) -> DialDestination:
        if scope != self.owner or operation_id not in self._approved:
            raise ResourceReadError("not_found")
        self._approved.remove(operation_id)
        if (branch_ref, contact_ref) != (self.refs.branch_ref, self.refs.contact_ref):
            raise ResourceReadError("revoked")
        item, events = await self._current()
        # KAT 설정을 기다리는 동안에도 원래 충돌·희망 시간·수신처는 달라질 수 있다.
        if not self._can_inquire(item, events):
            raise ResourceReadError("revoked")
        return DialDestination(
            branch_ref=branch_ref, contact_ref=contact_ref, phone_number=item.inquiry.phone_number
        )

    async def create(self, action: Action):
        raise ActionConflict("시간 문의는 일정을 추가할 수 없습니다.")

    async def update(self, action: Action):
        raise ActionConflict("시간 문의는 일정을 변경할 수 없습니다.")

    async def update_guarded(self, action: Action, *, expected_target_ref: str, gate: DispatchGate):
        raise ActionConflict("시간 문의는 일정을 변경할 수 없습니다.")

    async def verify(self, action: Action):
        raise ResourceReadError("unavailable")
