"""예약 권한이 없는 팀원에게 시간만 문의하는 시연용 가상 일정과 오프라인 모델."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.contracts import (
    Action,
    CalendarEvent,
    CalendarSnapshot,
    NotificationFacts,
    Scope,
    TimeWindow,
)
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    DialDestination,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
    TargetRefs,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalSource
from app.integration.connectors.kat import normalize
from app.runtime.checks import CheckLimits, overlaps

_SEOUL = ZoneInfo("Asia/Seoul")
_DAY = timedelta(days=1)


def _tomorrow(when: datetime) -> datetime:
    if when.utcoffset() is None:
        raise ValueError("시연 알림에는 수신 시간대가 필요합니다.")
    return when.astimezone(_SEOUL).replace(hour=0, minute=0, second=0, microsecond=0) + _DAY


def _period(day: datetime, start: int, end: int) -> TimeWindow:
    return TimeWindow(start=day.replace(hour=start), end=day.replace(hour=end))


class InquiryResources:
    """가상 원본은 알림의 수신일로 복원한다. 시연 번호는 승인한 발신부에만 제공한다."""

    def __init__(self, owner: Scope, number: str, now: Callable[[], datetime]):
        self.owner = owner
        self.now = now
        self._number = normalize(number)
        self.account = AccountChoice(
            account_id=owner.account_id or uuid5(owner.user_id, f"demo:{owner.assistant_id}"),
            label="시연용 가상 일정",
            writable_fields=(),
        )
        self._selected = owner.model_copy(update={"account_id": self.account.account_id})
        self._targets: dict[str, tuple[TargetCandidate, CheckLimits]] = {}
        self._events: dict[str, CalendarEvent] = {}
        self._synced_at = now()
        self._approved: dict[UUID, tuple[TargetRefs, datetime]] = {}

    def example(
        self, keyword: str, occurred_at: datetime
    ) -> tuple[NotificationFacts, CalendarSnapshot]:
        day = _tomorrow(occurred_at)
        events = ()
        if keyword in ("치과", "치과 예약"):
            start = day.replace(hour=15)
            facts = NotificationFacts(subject="치과 예약", starts_at=start)
            events = tuple(
                CalendarEvent(
                    event_id=f"demo-{kind}-{day.date()}",
                    revision="1",
                    title=title,
                    window=TimeWindow(start=start, end=start + timedelta(minutes=minutes)),
                )
                for kind, title, minutes in (
                    ("dental", facts.subject, 30),
                    ("meeting", "팀 회의", 60),
                )
            )
        elif keyword == "건강검진":
            facts = NotificationFacts(subject="건강검진", deadline=day + _DAY)
        else:
            raise ValueError("지원하지 않는 시연 주제입니다.")
        return facts, CalendarSnapshot(
            account_id=self.account.account_id,
            synced_at=occurred_at,
            period=TimeWindow(start=day, end=day + _DAY),
            events=events,
        )

    def register(self, source: ProposalSource, expires_at: datetime) -> CheckLimits:
        facts, calendar = self.example(source.facts.subject, source.occurred_at)
        if source.facts != facts:
            raise ValueError("시연 일정과 알림의 시각이 다릅니다.")
        day = calendar.period.start
        dental = facts.starts_at is not None
        event = calendar.events[0] if dental else None
        # 내일이 목요일이면 기존 예약과 겹치므로 그 다음 목·금을 문의한다.
        thursday = day + timedelta(days=(3 - day.weekday()) % 7 or 7)
        windows = (
            (_period(thursday, 13, 17), _period(thursday + _DAY, 9, 12))
            if dental
            else (_period(day, 9, 12),)
        )
        until = expires_at
        limits = CheckLimits(
            purpose="reschedule" if dental else "book",
            windows=windows,
            disclosures=(),
            dial_before=until,
            confirm_before=until,
            synced_since=source.occurred_at,
            original_period=calendar.period if dental else None,
        )
        kind = "dental" if dental else "checkup"
        branch = f"demo-{kind}"
        target = TargetCandidate(
            refs=TargetRefs(
                branch_ref=branch,
                service_ref=kind,
                contact_ref=str(uuid5(self.account.account_id, f"{branch}:{self._number}")),
                target_ref=event.event_id if event else None,
                booking_ref=f"visit-{event.event_id}" if event else None,
                account_id=self.account.account_id if event else None,
                event_id=event.event_id if event else None,
            ),
            destination="시연 팀원 · 가상 치과" if dental else "시연 팀원 · 가상 검진센터",
            relation="first",
            event=event,
            writable_fields=(),
        )
        entry = (target, limits)
        if self._targets.setdefault(source.resource_id, entry) != entry:
            raise ValueError("이미 등록한 시연 원본을 바꿀 수 없습니다.")
        self._events.update((event.event_id, event) for event in calendar.events)
        # 같은 캘린더에서 읽은 후보 구간에는 동일한 동기화 시각을 쓴다.
        self._synced_at = self.now()
        return limits

    async def list_accounts(self, scope: Scope) -> list[AccountChoice]:
        if scope not in (self.owner, self._selected):
            raise ResourceReadError("not_found")
        return [self.account]

    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        if scope != self._selected:
            raise ResourceReadError("not_found")
        return CalendarSnapshot(
            account_id=self.account.account_id,
            synced_at=self._synced_at,
            period=period,
            events=tuple(e for e in self._events.values() if overlaps(e.window, period)),
        )

    async def inspect_target(self, scope: Scope, query: TargetQuery) -> TargetInspection:
        if scope not in (self.owner, self._selected) or query.resource_id not in self._targets:
            raise ResourceReadError("not_found")
        target, limits = self._targets[query.resource_id]
        now = self.now()
        if now >= limits.dial_before:
            raise ResourceReadError("unavailable")
        if target.refs.account_id not in (
            None,
            scope.account_id,
        ) or query.candidate_event_id not in (None, target.refs.event_id):
            raise ResourceReadError("not_found")
        if query.previous:
            if query.previous != target.refs:
                raise ResourceReadError("revoked")
            target = target.model_copy(update={"relation": "same"})
        return TargetInspection(
            status="unique", candidates=(target,), checked_at=now, valid_until=limits.dial_before
        )

    def authorize(self, action: Action, resource_id: str) -> bool:
        """동일 작업에 대한 발신부의 bind가 성공한 다음에만 호출한다."""
        if (
            action.scope != self.owner
            or action.tool_name != "propose_booking"
            or resource_id not in self._targets
        ):
            return False
        target, limits = self._targets[resource_id]
        call = ApprovedCall.model_validate(action.arguments)
        req = call.requirements
        now = self.now()
        if (
            req.mode != "inquire_only"
            or call.disclosures
            or not target.matches_call(req)
            or req.windows != limits.windows
            or req.dial_before != limits.dial_before
            or now >= limits.dial_before
            or action.operation_id in self._approved
        ):
            return False
        self._approved = {key: item for key, item in self._approved.items() if now < item[1]}
        self._approved[action.operation_id] = (target.refs, limits.dial_before)
        return True

    async def resolve_contact(
        self, scope: Scope, branch_ref: str, contact_ref: str, operation_id: UUID
    ) -> DialDestination:
        if scope != self.owner or operation_id not in self._approved:
            raise ResourceReadError("not_found")
        refs, until = self._approved.pop(operation_id)
        if self.now() >= until or (branch_ref, contact_ref) != (refs.branch_ref, refs.contact_ref):
            raise ResourceReadError("revoked")
        return DialDestination(
            branch_ref=branch_ref, contact_ref=contact_ref, phone_number=self._number
        )

    async def create(self, action: Action):
        raise ActionConflict("문의 시연에서는 일정을 추가하지 않습니다.")

    async def update(self, action: Action):
        raise ActionConflict("문의 시연에서는 일정을 변경하지 않습니다.")

    async def update_guarded(self, action: Action, *, expected_target_ref: str, gate: DispatchGate):
        raise ActionConflict("문의 시연에서는 일정을 변경하지 않습니다.")

    async def verify(self, action: Action):
        raise ResourceReadError("unavailable")


class DemoInquiryModel(BaseChatModel):
    """서버가 조회한 가능 여부만 보고 문의 선택지를 요청한다."""

    @property
    def _llm_type(self) -> str:
        return "offline-inquiry"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        names = {tool.name for tool in kwargs.get("tools", ())}
        seen = {m.name: m.text for m in messages if isinstance(m, ToolMessage)}
        reads = ("inspect_booking", "check_availability")
        calls = []
        if "propose_booking" in names and "propose_booking" not in seen:
            for name in reads:
                if name in names and name not in seen:
                    calls.append({"name": name, "args": {}, "id": str(uuid4())})
            if (
                not calls
                and "inquire_only" in seen.get("inspect_booking", "")
                and "다른 일정이 없습니다" in seen.get("check_availability", "")
            ):
                calls.append(
                    {
                        "name": "propose_booking",
                        "args": {"option": "inquire_only"},
                        "id": str(uuid4()),
                    }
                )
        reply = AIMessage(
            content="" if calls else "시연용 시간 문의 상태를 확인해 주세요.", tool_calls=calls
        )
        return ChatResult(generations=[ChatGeneration(message=reply)])
