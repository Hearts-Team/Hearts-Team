"""승인 화면과 실제 발신을 같은 소유자의 일정 버전·수신처·희망 구간에 고정한다."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid5

from app.contracts import (
    Action,
    CalendarEvent,
    CalendarSnapshot,
    Scope,
    TimeWindow,
    Verdict,
    Verification,
)
from app.contracts.agenda import AgendaEntry
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    CalendarDispatch,
    CalendarResult,
    CalendarSupport,
    DialDestination,
    DurationEvidence,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
    TargetRefs,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import (
    BlockReason,
    DispatchState,
    RecheckPolicy,
    ResourceReadError,
)
from app.integration.agenda import Agenda, AgendaConflict, as_event
from app.proactivity.booking_store import Receipt
from app.runtime.checks import CheckLimits, overlaps

from .phone import CALL_WAIT_SECONDS


def checkup_reservation(title: str) -> bool:
    return "".join(title.split()) == "건강검진예약"


def checkup_only(receipt: Receipt) -> bool:
    """Android 검진 예약 알림으로 만든 접수만 문의 전용이다. 제목이 같은 다른 출처와 구별한다."""
    facts = receipt.periods.facts
    return bool(receipt.periods.original and facts and checkup_reservation(facts.subject))


def unique_checkup(item: AgendaEntry, events: tuple[CalendarEvent, ...]) -> bool:
    """같은 조회에서 시각과 이름이 같은 다른 검진을 발견하면 어느 쪽에도 전화하지 않는다."""
    if not item.window or not checkup_reservation(item.title):
        return False
    original = str(item.event_id)
    return not any(
        event.event_id != original
        and event.window.start == item.window.start
        and checkup_reservation(event.title)
        for event in events
    )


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
        changed: Callable[[], None] = lambda: None,
    ):
        self.agenda = agenda
        self.changed = changed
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
        self.calendar_support: CalendarSupport | None = None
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

    def allow_calendar(self) -> None:
        """확정한 시간으로 같은 일정의 시작과 종료를 옮길 수 있게 한다. allow_confirm 다음에 부른다."""
        if not self.duration:
            return  # 새 예약이거나 옮길 길이를 약속할 수 없다.
        # 마감 직전에 받은 확정 보고를 읽고 일정 반영을 요청할 시간
        until = self.limits.confirm_before + timedelta(minutes=2)
        self.limits = self.limits.model_copy(update={"calendar_before": until})
        self.account = self.account.model_copy(update={"writable_fields": ("start", "end")})
        self.calendar_support = CalendarSupport(
            conditional_revision=True,
            stop_before_send=True,
            verify_interval=True,
            recheck=RecheckPolicy(
                available_until=until + timedelta(minutes=5),
                min_interval_seconds=2,
                max_attempts=30,
            ),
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
            or (checkup_only(self.receipt) and not unique_checkup(item, events))
        ):
            # 본인이 일정을 고친 것이다. 권한 회수로 알리면 연결할 계정이 없는데 다시 연결하라고 한다.
            raise ResourceReadError("not_found")
        # 매번 DB를 읽되 모든 구간의 버전 집합이 같을 때만 같은 동기화 시각을 쓴다.
        stamp = tuple((e.event_id, e.revision) for e in events)
        if stamp != self._stamp:
            self._stamp, self._synced_at = stamp, self.now()
        return item, events

    async def checkup_number(self, refs: TargetRefs) -> str:
        """승인 화면에만 번호를 표시한다. 실행 기록이나 모델에 번호를 복사하지 않는다."""
        if not checkup_only(self.receipt) or refs != self.refs:
            raise ResourceReadError("not_found")
        item, events = await self._current()
        if not self._can_inquire(item, events):
            raise ResourceReadError("not_found")
        assert item.inquiry is not None  # _current가 원본의 문의처와 희망 시간을 확인했다.
        return item.inquiry.phone_number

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
            and event.event_id != self.resource_id
            and event.revision == self.conflict_revision
            and overlaps(event.window, item.window)
            for event in events
        )

    async def list_accounts(self, scope: Scope) -> list[AccountChoice]:
        if scope not in (self.owner, self.selected):
            raise ResourceReadError("not_found")
        return [self.account]

    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        # 확정된 구간처럼 승인한 구간 안에 드는 것만 읽는다. 그 밖의 일정은 볼 이유가 없다.
        if scope != self.selected or not any(
            p.start <= period.start and period.end <= p.end for p in self.periods
        ):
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
        # 일정은 통화가 끝난 뒤에 옮긴다. 발신 마감은 발신부와 후보 검사가 따로 지킨다.
        until = self.limits.calendar_before or self.limits.dial_before
        if checked >= until:
            raise ResourceReadError("not_found")
        target = TargetCandidate(
            refs=self.refs,
            destination=f"{item.inquiry.destination} · 끝 {item.inquiry.phone_number[-4:]}",
            relation="same" if query.previous else "first",
            event=as_event(item) if item.window else None,
            writable_fields=self.account.writable_fields,
            duration=self.duration,
            calendar_support=self.calendar_support,
        )
        return TargetInspection(
            status="unique",
            candidates=(target,),
            checked_at=checked,
            valid_until=until,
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
        raise ActionConflict("예약 전화는 일정을 추가할 수 없습니다.")

    async def update(self, action: Action):
        raise ActionConflict("승인 조건을 확인하지 않는 일정 변경은 지원하지 않습니다.")

    def _moved(self, action: Action) -> TimeWindow:
        """이 제안의 원본을 옮기는 작업에서만 새 구간을 읽는다."""
        arguments = action.arguments
        if (
            action.scope != self.selected
            or action.tool_name != "update_booking_calendar"
            or action.expected_revision != str(self.receipt.revision)
            or set(arguments) != {"event_id", "changes"}
            or arguments["event_id"] != self.resource_id
        ):
            raise ActionConflict("승인한 일정의 변경이 아닙니다.")
        return TimeWindow.model_validate(arguments["changes"])

    async def update_guarded(
        self, action: Action, *, expected_target_ref: str, gate: DispatchGate
    ) -> CalendarDispatch:
        """시작과 종료만 바꾼다. 승인 때의 버전인지, 새 시간이 비었는지는 쓰는 쪽이 잠금 안에서 본다."""
        window = self._moved(action)
        if not self.calendar_support or expected_target_ref != self.refs.target_ref:
            raise ActionConflict("일정 변경을 승인하지 않은 예약입니다.")

        def reply(dispatch: DispatchState, reason: BlockReason | None = None) -> CalendarDispatch:
            outcome = {"sent": "succeeded", "not_sent": "failed", "unknown": "unknown"}[dispatch]
            return CalendarDispatch(
                dispatch=dispatch,
                reason=reason,
                result=CalendarResult(
                    operation_id=action.operation_id,
                    outcome=outcome,
                    execution_confirmed=dispatch == "sent",
                ),
            )

        now = self.now()
        if not gate.allows(now):
            return reply("not_sent", "expired" if now >= gate.send_before else "stopped")
        try:
            # 작업 ID를 버전으로 남겨, 응답을 잃어도 이 작업이 쓴 것인지 원본만 읽고 가린다.
            await self.agenda.book(
                self.receipt.calendar_id,
                self.receipt.revision,
                window,
                event_id=self.receipt.calendar_id,
                revision=action.operation_id,
            )
        except AgendaConflict:
            return reply("not_sent", "target_changed")
        except ResourceReadError:
            self.changed()
            return reply("unknown")
        self.changed()
        return reply("sent")

    async def verify(self, action: Action) -> Verification:
        """원본을 읽기만 한다. 시각이 같아도 이 작업이 쓴 버전이 아니면 반영됐다고 하지 않는다."""
        window = self._moved(action)
        item = await self.agenda.get(self.receipt.calendar_id)
        verdict = Verdict.UNKNOWN
        if item.revision == action.operation_id and item.window == window:
            verdict = Verdict.APPLIED
        elif str(item.revision) == action.expected_revision:
            verdict = Verdict.NOT_APPLIED
        evidence = {
            "account_id": str(self.agenda.account),
            "event_id": self.resource_id,
            "revision": str(item.revision),
        }
        if item.window:
            evidence |= item.window.model_dump(mode="json")
        return Verification(
            operation_id=action.operation_id,
            verdict=verdict,
            checked_at=self.now(),
            evidence=evidence,
        )
