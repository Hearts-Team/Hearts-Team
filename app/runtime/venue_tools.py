"""기존 Agent Loop에 추가하는 매장 도구. 조회와 승인 후 다음 행동은 모델이 정한다."""

import json
import logging
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid5

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import InjectedToolArg, tool
from psycopg import Error as DatabaseError
from pydantic import AwareDatetime, Field, PositiveInt, PrivateAttr

from app.contracts import (
    Action,
    Approval,
    ApprovalField,
    ApprovalPreview,
    ApprovalStatus,
    Clarification,
    ClarificationAnswer,
    Task,
    TaskStatus,
    ToolOutcome,
    ToolResult,
)
from app.contracts._base import Contract
from app.contracts.agenda import AgendaEntry
from app.contracts.interfaces import ActionConflict, Arguments, ToolSpec
from app.contracts.operations import ResourceReadError
from app.integration.notice_times import SEOUL
from app.integration.venues import (
    Book,
    CalendarPlan,
    CalendarRequest,
    Changed,
    Ledger,
    Offer,
    Reservation,
    Source,
)

from .previews import RunPreviews
from .state import AgentState
from .venue_agenda import agenda_spec

CHAT_ACTIONS = {"remember_preference", "reserve_venue", "save_venue_schedule"}
BOOK_ERRORS = (Changed, ResourceReadError, DatabaseError, TimeoutError, ConnectionError)

CAPABILITIES = {
    "visit_history": "시연 데이터의 결제처와 방문 횟수, 영업 정보를 조회한다.",
    "venue_availability": "본인 일정에 맞춰 방문 매장의 잔여 좌석과 이동 가능한 시간을 조회한다.",
    "reserve_venue": "사용자가 고른 매장 한 건을 별도 승인 후 시연 장부에 예약한다.",
    "venue_reservations": "본인 일정에 연결된 시연 매장의 예약 원본을 조회한다.",
    "prepare_venue_calendar": "확인된 예약으로 기기 캘린더에 저장할 내용을 제안한다. 기기에서 따로 승인해야 한다.",
}

RULES = """매장 도구는 시연 자료에만 접근한다. 이 자료를 외부 검색, 전화나 다른 서비스로 보내지 않는다.
일정 참조는 get_schedule이나 이전 실행에서 확인된 event_ref만 쓴다. 제안 수락은 조사에 대한 동의다.
이미 알려진 일정과 조건은 다시 묻지 않는다. 방문 이력은 visit_history에서 확인하고 선호와 현재 요청을 반영한다.
약속 제목으로 인원과 이용 시간을 추측하지 않는다. 조회해도 모르는 조건만 ask_user로 함께 묻는다.
앞 예약의 인원은 사용자가 바꾸지 않으면 이어 쓸 수 있다. 시연 매장은 예약 앱을 묻지 않는다.
예약 후보는 venue_availability가 반환한 시간 중에서 고른다. 이용 시간이 바뀌면 분 단위로 다시 조회한다.
추천 근거는 실제 방문 횟수나 앞 예약에서의 도보 시간처럼 조회된 사실로 짧게 설명한다.
예약할 때는 ask_user의 질문에 추천 근거를 넣고 options에는 조회한 label을 그대로 넣는다.
후보가 하나뿐이어도 보류할 선택지를 둔다. 고른 후보와 일치하는 slot_id에만 승인을 요청한다.
가능한 후보가 없거나 거절하면 기존 예약은 유지한다. 사용자가 여전히 원할 때만 다른 조건을 제안한다.
한 실행에서 같은 승인 도구를 두 번 요청할 수 없다. 다음 방문을 임의로 예약하지 않는다.
예약 성공은 장부에서 확인된 값만 안내한다. 캘린더 미리보기는 실제 저장이나 알림 등록을 뜻하지 않는다."""

NEXT_VISIT_RULES = """reserve_venue가 성공하면 확정 내역부터 안내한다. 첫 예약 결과의 next_visits는
같은 인원이 종료 후 걸어서 갈 수 있는 다른 방문처별 첫 가능 시각과 그때 가능한 이용 시간(분)이다.
이 목록은 제안에만 사용한다. 성공이 확인되지 않았거나 목록이 없으면 다음 장소를 먼저 제안하지 않는다.
사용자가 다음 활동을 말하지 않았어도 일정의 목적과 남은 시간, 취향, 방문 횟수와 이동 시간을
고려해 앞 활동과 잘 어울리는 곳이 있으면 지금 최종 답변에서 먼저 한 곳을 제안한다.
후보의 label을 그대로 한 번 쓰고 추천 이유와 도보 시간을 짧게 알린 뒤 의향과 모르는 조건만 묻는다.
첫 요청이 한 장소에 관한 것만으로 다음 활동까지 거절했다고 보지 않는다.
명시적으로 한 곳만 원하거나 거절한 경우, 근거가 부족하거나 맞는 후보가 없으면 제안을 생략한다.
제안은 예약이 아니다. 이때는 ask_user나 추가 승인을 요청하지 말고 다음 대화에서 이어간다."""

CALENDAR_RULES = """예약할 때 사용자가 이 일정의 알림 시각을 직접 요청했다면 요청일 기준 한국
시각(시간대 포함)으로 계산해 reserve_venue의 calendar_request에 넣는다. 예약 시각을 알림으로
쓰지 않는다. 기기 저장 거절은 decline, 알림 없이 일정만 원하면 events_only, 언급이 없으면 null이다.
첫 예약은 다음 방문 제안을 우선한다. 그 한 건을 바로 저장해 달라고 명시한 경우에만
calendar_request에 events_only 또는 요청한 알림 시각을 넣고 성공 후 그 예약 번호로 미리보기를 준비한다.
후속 예약 성공 결과에 calendar_offer가 있고 요청한 방문이 모두 확정됐으면 추가 채팅을 기다리지 말고
지금 prepare_venue_calendar를 호출한다. 거절·보류하거나 예약이 더 남았으면 생략한다.
알림은 명시한 유효한 요청만 반영한다. 저장 의향이나 알림 시간을 다시 묻지 않는다.
별도 대화에서 기기 저장을 요청하면 장부에서 확인한 예약 번호와 요청한 remind_at만 사용한다.
최종 답변에는 예약 결과와 미리보기 성공 여부를 구분한다. 저장과 알림 등록은 기기에서 별도 승인한다."""

CHOICE_RULES = """장소를 정하는 제안을 수락했거나 매장 선택·예약을 원하면 venue_availability의
purpose를 choose로 한다. 단순 정보 조회만 원하면 lookup이다. 매장과 시간을 직접 말해도
예약 전에는 이 실행에서 사용자가 고르는 단계가 필수다. choices에서 요청에 맞는 후보만 골라
ask_user를 호출한다. options에는 label 원문 1~7개와 마지막에 '보류'를 넣는다.
채팅으로 나열하고 끝내지 않는다. 요청과 맞는 후보가 없다면 lookup으로 제약을 확인하고
대신 예약하지 않는다. 보류하면 멈춘다. 선택한 한 건은 reserve_venue로 별도 승인을 받는다."""


def _pending_labels(messages: Sequence[BaseMessage]) -> set[str]:
    """마지막 좌석 조회 턴에서 병렬로 받은 후보를 모은다. 이전 조건의 후보는 섞지 않는다."""
    labels = set()
    found = False
    for result in reversed(messages):
        if found and isinstance(result, AIMessage):
            break
        if not isinstance(result, ToolMessage):
            continue
        if result.name == "ask_user":
            return set()
        if result.name != "venue_availability":
            continue
        found = True
        try:
            data = json.loads(result.text)
        except ValueError:
            continue  # 조회 실패나 도구 인자 오류
        if isinstance(data, dict):
            labels.update(row["label"] for row in data.get("choices", ()))
    return labels


def review_choice(state: AgentState, reply: AIMessage) -> str | None:
    """선택이 빠졌을 때만 보완을 요청한다. 이미 승인 절차를 거친 실행은 다음 대화로 넘긴다."""
    if "reserve_venue" in state.get("requested", ()):
        return None
    calls = reply.tool_calls
    if calls and not any(c["name"] in {"ask_user", "reserve_venue"} for c in calls):
        return None
    labels = _pending_labels(state["messages"])
    if not labels:
        return None
    if len(calls) == 1 and calls[0]["name"] == "ask_user":
        options = calls[0]["args"].get("options")
        if (
            isinstance(options, list)
            and 2 <= len(options) <= 8
            and options[-1] == "보류"
            and all(isinstance(o, str) and o in labels for o in options[:-1])
            and len(set(options)) == len(options)
        ):
            return None
    return "직전 조회에 맞게 선택지를 다시 구성하세요. " + CHOICE_RULES


class _Lookup(Contract):
    event_ref: str
    party_size: PositiveInt
    duration_minutes: PositiveInt
    on_date: date | None = None


class _Availability(_Lookup):
    purpose: Literal["lookup", "choose"] = Field(
        description="방문지 선택·예약은 choose, 단순 조회는 lookup"
    )


class _Reserve(Contract):
    slot_id: UUID
    offer: Annotated[Offer, InjectedToolArg]
    action: Annotated[Action, InjectedToolArg]


class _DeviceReserve(_Reserve):
    calendar_request: CalendarRequest | None = Field(
        default=None,
        description="명시한 알림 시각(ISO 8601), 저장 거절은 decline, 알림 제외는 events_only, 그 외 null",
    )


def event_ref(source: Source) -> str:
    return uuid5(source.round_id, f"{source.event_id}:{source.revision}").hex


def payload(data: object) -> tuple[str, ToolOutcome]:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")), ToolOutcome.SUCCEEDED


def unavailable() -> tuple[str, ToolOutcome]:
    return "일정이나 매장 원본, 요청 조건을 다시 확인하세요.", ToolOutcome.FAILED


def describe(row: Reservation) -> dict:
    return row.model_dump(mode="json", exclude={"operation_id"})


def _next_visits(
    ledger: Ledger, source: Source, event: AgendaEntry, row: Reservation, now: datetime
) -> list[dict]:
    """장소를 고르지 않고 매장별 첫 빈자리만 요약한다. 예약 가능한 참조는 발급하지 않는다."""
    if ledger.rows(source) != (row,):
        return []
    categories = {v.merchant_id: v.category for v in ledger.venues}
    day = row.ends_at.astimezone(SEOUL).date()
    first: dict[str, Offer] = {}
    durations: dict[tuple[str, datetime], list[int]] = {}
    for minutes in sorted({m for v in ledger.venues for m in v.durations}):
        for offer in ledger.offers(source, event, now, row.party_size, minutes, on_date=day):
            slot = offer.slot
            if slot.merchant_id == row.merchant_id:
                continue
            durations.setdefault((slot.merchant_id, slot.starts_at), []).append(minutes)
            earliest = first.get(slot.merchant_id)
            if not earliest or slot.starts_at < earliest.slot.starts_at:
                first[slot.merchant_id] = offer
    return [
        {
            "label": f"{offer.slot.merchant} {offer.slot.starts_at:%H:%M}",
            "category": categories[key],
            "walk_minutes": offer.walk_minutes,
            "visits": offer.visits,
            "available_minutes": durations[key, offer.slot.starts_at],
        }
        for key, offer in first.items()
    ]


class VenueTools(Contract):
    """조회한 참조와 승인 대조값만 실행 체크포인트에 남긴다."""

    round_id: UUID
    chat_only: bool = False
    confirmed: dict[str, tuple[Reservation, ...]] = Field(default_factory=dict, repr=False)
    events: dict[str, Source] = Field(default_factory=dict)
    offers: dict[str, Offer] = Field(default_factory=dict, repr=False)
    draft: CalendarPlan | None = None
    draft_source: Source | None = None
    previous: Source | None = None
    previous_run_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    receipt: Reservation | None = Field(default=None, exclude_if=lambda v: v is None)
    _next_labels: tuple[str, ...] = PrivateAttr(default=())

    def suggested_visit(self, message: str) -> tuple[UUID, str] | None:
        """제안 수락으로 시작한 대화 원문 대신 장부에서 만든 표시값 한 개만 이어간다."""
        matches = [label for label in self._next_labels if label in message]
        if self.receipt and len(matches) == 1:
            return self.receipt.reservation_id, matches[0]
        return None

    def restore(self, saved: "VenueTools") -> None:
        """그래프를 재개할 때 이미 바인딩한 도구가 같은 시점의 조회값을 사용한다."""
        if (
            saved.round_id != self.round_id
            or saved.previous != self.previous
            or saved.previous_run_id != self.previous_run_id
            or saved.chat_only != self.chat_only
        ):
            raise ActionConflict("저장한 매장 조회 범위가 다릅니다.")
        self.confirmed = saved.confirmed
        self.receipt = saved.receipt
        self.events = saved.events
        self.offers = saved.offers
        self.draft = saved.draft
        self.draft_source = saved.draft_source

    def bind(self, event: AgendaEntry) -> str:
        source = Source(round_id=self.round_id, event_id=event.event_id, revision=event.revision)
        ref = event_ref(source)
        self.events[ref] = source
        return ref

    def match(self, action: Action) -> Offer:
        offer = Offer.model_validate(action.arguments["offer"])
        key = str(offer.slot_id)
        if (
            action.tool_name != "reserve_venue"
            or action.arguments.get("slot_id") != key
            or self.offers.get(key) != offer
            or offer.source.round_id != self.round_id
        ):
            raise ActionConflict("승인한 후보와 다릅니다.")
        return offer

    def specs(
        self,
        book: Book,
        task: Task,
        run_id: UUID,
        mode: str,
        now: Callable[[], datetime],
        stopped: Callable[[], bool],
        question: Clarification | None,
        answer: ClarificationAnswer | None,
    ) -> list[ToolSpec]:
        @tool(response_format="content_and_artifact")
        async def visit_history() -> tuple[str, ToolOutcome]:
            """과거 거래에서 방문한 시연 매장의 ID, 업종, 방문 횟수, 한국 영업시간과 이용 가능 분을 조회한다."""
            ledger = await book.read()
            if not ledger or ledger.round_id != self.round_id:
                return unavailable()
            counts = ledger.visits(now())
            return payload(
                [
                    {
                        **v.model_dump(mode="json", exclude={"occupied", "walk"}),
                        "visits": counts[v.merchant_id],
                    }
                    for v in ledger.venues
                    if counts[v.merchant_id]
                ]
            )

        @tool(
            args_schema=_Lookup if self.chat_only else _Availability,
            response_format="content_and_artifact",
        )
        async def venue_availability(
            event_ref: str,
            party_size: PositiveInt,
            duration_minutes: PositiveInt,
            on_date: date | None = None,
            purpose: Literal["lookup", "choose"] = "lookup",
        ) -> tuple[str, ToolOutcome]:
            """일정 참조, 인원, 이용 시간(분)에 맞는 결제처별 빈 시간과 앞 예약에서 걸어갈 시간을 확인한다.
            한국 날짜(YYYY-MM-DD) 생략 시 매장별 첫 가능일을 조회한다.
            """
            try:
                source = self.events[event_ref]
                ledger, event = await book.current(source)
                offers = ledger.offers(
                    source, event, now(), party_size, duration_minutes, on_date=on_date
                )
            except (KeyError, Changed, ResourceReadError):
                return unavailable()
            rows = []
            for offer in offers:
                slot_id = str(offer.slot_id)
                self.offers[slot_id] = offer
                rows.append(
                    {
                        "slot_id": slot_id,
                        "label": offer.slot.label,
                        "merchant_id": offer.slot.merchant_id,
                        "visits": offer.visits,
                        "walk_minutes": offer.walk_minutes,
                    }
                )
            if purpose == "choose" and not self.chat_only:
                return payload({"choices": rows})
            return payload(rows)

        @tool(response_format="content_and_artifact")
        async def venue_reservations(event_ref: str) -> tuple[str, ToolOutcome]:
            """일정에 연결된 시연 매장 예약 번호·상태·시간·장소·인원을 장부에서 읽는다."""
            try:
                source = self.events[event_ref]
                ledger, _ = await book.current(source)
                self.confirmed[event_ref] = ledger.rows(source)
                return payload([describe(r) for r in self.confirmed[event_ref]])
            except (KeyError, Changed, ResourceReadError):
                return unavailable()

        @tool(response_format="content_and_artifact")
        async def prepare_venue_calendar(
            event_ref: str,
            reservation_ids: list[UUID] | None = None,
            remind_at: AwareDatetime | None = None,
        ) -> tuple[str, ToolOutcome]:
            """기기 저장 미리보기. 직전 calendar_offer 전체는 예약 번호와 알림을 null로 두어도 된다.
            별도 요청은 확정된 예약 번호 목록과 요청한 미래 알림 시각(시간대 포함) 또는 null을 쓴다.
            """
            try:
                source = self.events[event_ref]
                ledger, _ = await book.current(source)
                at = now()
                if self.receipt:
                    ids, reminder = ledger.calendar_offer(source, run_id, mode, self.receipt, at)
                    if reservation_ids is None and ids == [self.receipt.reservation_id]:
                        return unavailable()
                    if reservation_ids is not None and (
                        len(reservation_ids) != len(ids) or set(reservation_ids) != set(ids)
                    ):
                        return unavailable()
                    reservation_ids, remind_at = ids, reminder
                if not reservation_ids:
                    return unavailable()
                plan = ledger.plan(source, reservation_ids, remind_at, at)
            except (KeyError, *BOOK_ERRORS):
                return unavailable()
            if self.draft and self.draft != plan:
                return "이미 다른 미리보기가 준비되어 있습니다.", ToolOutcome.FAILED
            self.draft, self.draft_source = plan, source
            return payload(
                {
                    "preview": [describe(r) for r in plan.reservations],
                    "remind_at": plan.remind_at.isoformat() if plan.remind_at else None,
                    "saved": False,
                }
            )

        def prepare(arguments: Arguments) -> Arguments:
            candidate = self.offers.get(arguments["slot_id"])
            if not candidate or candidate.slot.starts_at <= now():
                raise ValueError("매장과 시간을 다시 조회하세요.")
            if (
                not question
                or question.status != "answered"
                or not answer
                or not answer.option_id
                or question.question_id != answer.question_id
            ):
                raise ValueError("조회한 매장과 시간을 ask_user 선택지로 제시하세요.")
            selected = next(
                (o.label for o in question.preview.options if o.id == answer.option_id), None
            )
            if selected != candidate.slot.label or any(
                other != candidate and other.slot.label == selected
                for other in self.offers.values()
            ):
                raise ValueError("ask_user에서 사용자가 고른 후보의 slot_id만 허용합니다.")
            return {**arguments, "offer": candidate.model_dump(mode="json")}

        def preview(action: Action) -> ApprovalPreview:
            slot = self.match(action).slot
            minutes = (slot.ends_at - slot.starts_at).seconds // 60
            return ApprovalPreview(
                title="시연 매장 예약",
                fields=(
                    ApprovalField(label="매장", value=slot.merchant),
                    ApprovalField(label="장소", value=slot.location),
                    ApprovalField(
                        label="한국 시간",
                        value=f"{slot.starts_at:%Y-%m-%d %H:%M}~{slot.ends_at:%H:%M}",
                    ),
                    ApprovalField(
                        label="인원과 이용 시간", value=f"{slot.party_size}명 · {minutes}분"
                    ),
                ),
                notice="시연 장부에 이 예약 한 건만 등록합니다.",
                approve_label="한 곳 예약하기",
            )

        async def recover(action: Action) -> ToolResult:
            offer = self.match(action)
            if action.scope != task.scope or action.task_id != task.task_id:
                raise ActionConflict("다른 실행의 예약입니다.")
            try:
                ledger, event = await book.current(offer.source)
                row = ledger.verified(offer, action.operation_id)
                self.receipt = row
            except (Changed, ResourceReadError):
                return ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.UNKNOWN)
            data = describe(row)
            if not self.chat_only and not offer.previous:
                try:
                    visits = _next_visits(ledger, offer.source, event, row, now())
                except Exception:
                    # 부가 정보 계산 실패로 확정된 예약에 재승인을 요구하지 않는다.
                    logging.getLogger(__name__).warning("예약 후 방문 후보 계산 실패")
                    visits = []
                self._next_labels = tuple(visit["label"] for visit in visits)
                data["next_visits"] = visits
            elif not self.chat_only:
                try:
                    ids, reminder = ledger.calendar_offer(offer.source, run_id, mode, row, now())
                except Changed:
                    pass
                else:
                    data["calendar_offer"] = {
                        "event_ref": event_ref(offer.source),
                        "reservation_ids": [str(key) for key in ids],
                        "remind_at": reminder.astimezone(SEOUL).isoformat() if reminder else None,
                    }
            return ToolResult(
                operation_id=action.operation_id, outcome=ToolOutcome.SUCCEEDED, data=data
            )

        @tool(args_schema=_Reserve if self.chat_only else _DeviceReserve)
        async def reserve_venue(
            slot_id: UUID,
            *,
            offer: Offer,
            action: Action,
            calendar_request: CalendarRequest | None = None,
        ) -> ToolResult:
            """사용자가 선택한 slot_id 한 건의 승인을 요청하고 승인 후 시연 매장 장부에 등록해 재조회한다."""
            if (
                action.scope != task.scope
                or action.task_id != task.task_id
                or self.match(action) != offer
                or offer.slot_id != slot_id
            ):
                raise ActionConflict("승인 범위가 다릅니다.")
            try:
                await book.reserve(
                    offer,
                    action.operation_id,
                    now,
                    stopped,
                    run_id=run_id,
                    mode=mode,
                    previous_run_id=self.previous_run_id,
                    calendar_request=calendar_request,
                )
            except Changed:
                return ToolResult(
                    operation_id=action.operation_id,
                    outcome=ToolOutcome.FAILED,
                    error="약속 또는 좌석이 달라졌거나 요청을 중단했습니다.",
                )
            return await recover(action)

        return [
            ToolSpec(tool=visit_history, needs_approval=False, display_name="결제처 조회"),
            ToolSpec(tool=venue_availability, needs_approval=False, display_name="매장 좌석 확인"),
            ToolSpec(tool=venue_reservations, needs_approval=False, display_name="매장 장부 조회"),
            agenda_spec(self, book, task, now, stopped)
            if self.chat_only
            else ToolSpec(
                tool=prepare_venue_calendar, needs_approval=False, display_name="캘린더 미리보기"
            ),
            ToolSpec(
                tool=reserve_venue,
                needs_approval=True,
                display_name="시연 매장 예약",
                prepare=prepare,
                target_key=lambda args: args["slot_id"],
                preview=preview,
                recover=recover,
                retry_on_unknown=False,
            ),
        ]

    async def publish(
        self, book: Book, approval: Approval | None, run_id: UUID, mode: str, now: datetime
    ) -> tuple[CalendarPlan | None, bool]:
        """도구가 실제로 만든 결과만 노출한다. 대화 내용이나 다음 도구를 결정하지 않는다."""
        booking = approval and approval.action.tool_name == "reserve_venue"
        if self.draft and self.draft_source and not booking:
            await book.remember(self.draft_source, run_id, mode, now, self.draft)
            return self.draft, False
        if not approval and not self.receipt and self.previous and self.previous_run_id:
            # 예약을 조회하고 요청 조건을 조율한 대화에서도 검증한 원본만 이어간다.
            if rows := self.confirmed.get(event_ref(self.previous)):
                try:
                    await book.carry_over(
                        self.previous_run_id, run_id, self.previous, rows, mode, now
                    )
                except BOOK_ERRORS:
                    return None, False
                return None, True
        if not booking:
            return None, bool(self.receipt)
        offer = self.match(approval.action)
        self.receipt = None
        try:
            ledger, _ = await book.current(offer.source)
            if approval.status == ApprovalStatus.APPROVED:
                try:
                    self.receipt = ledger.verified(offer, approval.action.operation_id)
                except Changed:
                    if ledger.rows(offer.source) != offer.previous:
                        return None, False
            if self.receipt:
                if not self.draft or self.draft_source != offer.source:
                    return None, True
                try:
                    await book.remember(
                        offer.source, run_id, mode, now, self.draft, booking=self.receipt
                    )
                except (DatabaseError, TimeoutError, ConnectionError):
                    # 쓰기 응답을 잃었으면 재실행하지 않고 기기에서 읽을 원본과 대조한다.
                    saved = await book.restore(run_id, now)
                    if (
                        saved.source != offer.source
                        or saved.mode != mode
                        or saved.calendar != self.draft
                    ):
                        return None, True
                return self.draft, False
            if offer.previous and ledger.rows(offer.source) == offer.previous:
                if self.previous_run_id and self.previous == offer.source:
                    await book.carry_over(
                        self.previous_run_id, run_id, offer.source, offer.previous, mode, now
                    )
                else:
                    await book.remember(offer.source, run_id, mode, now)
                return None, True
        except (KeyError, *BOOK_ERRORS):
            # 이어가기 확인 실패로 이미 처리한 승인·거절 결과를 덮거나 다시 예약하지 않는다.
            return None, bool(self.receipt)
        return None, False

    def with_booking(self, message: str) -> str:
        if row := self.receipt:
            return f"{row.label} · {row.location}\n예약 번호 {row.reservation_id} · {row.status}\n\n{message}"
        return message

    def chat_receipt(self, approval: Approval | None, previews: RunPreviews) -> str | None:
        decision = self._decision(approval, previews)
        if not decision:
            return None
        return self.with_booking(decision)

    def _decision(self, approval: Approval | None, previews: RunPreviews) -> str | None:
        """모델이 쓴 완료 문구와 무관하게 기존 승인 결정과 도구의 실제 결과를 표시한다."""
        if not approval or approval.action.tool_name not in CHAT_ACTIONS:
            return None
        preview = previews.result(
            TaskStatus.COMPLETED,
            approval.status,
            unknown=approval.recovery_reason == "unknown_outcome",
        )
        if approval.status in (ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED):
            return preview.notice
        card = approval.preview
        field = previews.calls.get(previews.approval_call)
        if not field or not card or approval.status != ApprovalStatus.APPROVED:
            return preview.notice or "처리 결과를 확인하지 못했습니다."
        summary = f"{field.label} · {field.value}"
        if field.outcome != ToolOutcome.SUCCEEDED:
            return summary
        if approval.action.tool_name == "reserve_venue":
            row = self.receipt
            if not row or row.operation_id != approval.action.operation_id:
                return f"{field.label} · 장부 확인이 필요합니다. 다시 예약하지 말고 예약 내역을 조회하세요."
            return summary
        if approval.action.tool_name == "save_venue_schedule":
            return "\n".join([summary, *(f.value for f in card.fields), card.notice or ""])
        return summary
