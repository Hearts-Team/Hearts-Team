"""승인한 문의에서 안내받은 시간을 예약처에 확정하고, 따로 승인받아 Hearts 일정에 반영한다.

시험 예약처와 별도 등록한 예약처를 구분한다. 연결이 없으면 카드도 만들지 않는다.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Literal, Protocol
from uuid import UUID, uuid5

import sqlalchemy as sa
from fastapi import HTTPException, Request
from psycopg import Error as DatabaseError
from pydantic import AwareDatetime

from app.contracts import (
    Action,
    CalendarEvent,
    Scope,
    TimeWindow,
    ToolOutcome,
    ToolResult,
    Verdict,
    Verification,
)
from app.contracts._base import Contract
from app.contracts.agenda import AgendaEntry
from app.contracts.inbox import Button, Card, Command
from app.contracts.interfaces import ActionConflict, ExecutionClaim, StoredOperation
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda, AgendaConflict
from app.proactivity.booking_store import Receipt
from app.runtime.check_results import _time
from app.runtime.check_state import ClosedCheck
from app.runtime.router import completed_checks

from .booking import available_windows
from .booking_partner import Partner
from .inquiry import checkup_only

# 예약처를 부르기 전에 멈춘 시도. 예약처가 거절했거나 기록이 지워진 경우와 구분한다.
_NOT_SENT = {"dispatch": "not_sent"}


class Reservation(Contract, frozen=True):
    """예약처에 보내는 전부. 이름, 연락처, 일정 제목은 보내지 않는다."""

    owner: Scope
    run_id: UUID
    inquiry_id: UUID
    clinic_ref: str
    source_id: UUID
    source_revision: UUID
    window: TimeWindow


class ClinicReceipt(Contract, frozen=True):
    receipt_id: UUID
    operation_id: UUID
    booking: Reservation
    status: Literal["confirmed", "declined"]
    version: int
    recorded_at: AwareDatetime


class ClinicDesk(Protocol):
    async def book(self, operation_id: UUID, booking: Reservation) -> ClinicReceipt:
        """같은 operation_id에는 처음 만든 기록을 반환한다. 받을 수 없는 시간은 declined다.

        소유자의 일정 잠금 안에서 부른다. 네트워크나 Runtime 저장소를 쓰는 예약처는 연결하지 않는다.
        """
        ...

    async def receipt(self, owner: Scope, operation_id: UUID) -> ClinicReceipt | None:
        """예약처의 현재 기록만 읽는다. 다른 소유자의 기록은 없는 것으로 답한다."""
        ...


@dataclass(frozen=True)
class _Step:
    card: Card
    run: dict[str, Callable[[], Awaitable[None]]]


@dataclass(frozen=True)
class _Inquiry:
    """소유자가 승인해 실제로 마친 문의 한 건과 그때의 일정 버전."""

    closed: ClosedCheck
    receipt: Receipt
    slots: tuple[TimeWindow, ...]
    checkup: bool

    @property
    def phone(self) -> Action:
        return self.closed.execution.phone.action

    @property
    def move(self) -> bool:
        return self.receipt.periods.original is not None

    @property
    def destination(self) -> str:
        return self.closed.execution.candidate.view.approval.destination

    def reservation(self, slot: TimeWindow) -> Reservation:
        return Reservation(
            owner=self.closed.scope,
            run_id=self.closed.run_id,
            inquiry_id=self.phone.operation_id,
            clinic_ref=self.closed.execution.candidate.target_refs.branch_ref,
            source_id=self.receipt.calendar_id,
            source_revision=self.receipt.revision,
            window=slot,
        )


def _now() -> datetime:
    return datetime.now(UTC)


def _desk(request: Request) -> ClinicDesk | Partner | None:
    lab = getattr(request.app.state, "journey_lab", None)
    return getattr(lab, "clinic", None) if lab else getattr(request.state, "booking_partner", None)


@asynccontextmanager
async def _safe():
    try:
        yield
    except (ActionConflict, AgendaConflict):
        raise HTTPException(409, "예약 상태가 바뀌었어요. 새로고침해 주세요.") from None
    except (
        ResourceReadError,
        DatabaseError,
        sa.exc.SQLAlchemyError,
        TimeoutError,
        ConnectionError,
    ):
        raise HTTPException(503, "예약 상태를 확인하지 못했어요. 다시 시도해 주세요.") from None


async def _inquiry(request: Request, agenda: Agenda, closed: ClosedCheck) -> _Inquiry | None:
    execution, result = closed.execution, closed.booking_result
    if (
        not closed.expires_at
        or closed.expires_at <= _now()
        or not result
        or result.outcome not in ("ANSWERED", "ALTERNATIVE")
        or not execution
        or execution.cancelled
        or not execution.decision.decision.approve
    ):
        return None
    report = execution.phone.evidence
    terms = execution.grant.phone.requirements
    if (
        terms.mode != "inquire_only"
        or not report
        or report.report != "final"
        or report.operation_id != execution.phone.action.operation_id
        or report.answer not in ("answered", "alternatives")
    ):
        return None
    slots = tuple(w for w in terms.windows if w.start in report.alternatives)
    if not slots:
        return None
    rows = await asyncio.to_thread(
        request.state.booking.store.sources, closed.scope, proposal_id=closed.proposal_id
    )
    if len(rows) != 1:
        return None
    receipt = Receipt.read(rows[0])
    if checkup_only(receipt):
        return None  # 검진 예약 문자에서 시작한 문의는 예약처 확정으로 이어지지 않는다.
    refs = execution.candidate.target_refs
    # 문의한 곳, 일정, 버전이 승인 화면을 만든 접수와 모두 같아야 한다.
    if (
        refs.service_ref != str(receipt.calendar_id)
        or refs.contact_ref != str(uuid5(receipt.event_id, str(receipt.revision)))
        or refs.branch_ref != str(uuid5(agenda.account, str(receipt.calendar_id)))
        or bool(refs.target_ref) != (receipt.periods.original is not None)
        or execution.candidate.event_revision not in (None, str(receipt.revision))
        or any(slot not in receipt.periods.windows for slot in slots)
    ):
        return None
    checkup = False
    if not receipt.periods.original:
        # 검진은 마감을 유지한다. 다른 신청 마감은 종전처럼 일정 추가를 따로 승인할 수 있다.
        try:
            item = await agenda.get(receipt.calendar_id)
            checkup = item.revision == receipt.revision and "건강검진" in "".join(
                item.title.split()
            )
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
    return _Inquiry(closed, receipt, slots, checkup)


def _applied(saved: StoredOperation) -> bool:
    if isinstance(saved, ToolResult):
        return saved.outcome == ToolOutcome.SUCCEEDED
    return isinstance(saved, Verification) and saved.verdict == Verdict.APPLIED


def _failed(saved: StoredOperation) -> bool:
    return isinstance(saved, ToolResult) and saved.outcome == ToolOutcome.FAILED


def _json(window: TimeWindow) -> dict[str, str]:
    return {
        "start": window.start.astimezone(UTC).isoformat(),
        "end": window.end.astimezone(UTC).isoformat(),
    }


def _span(window: TimeWindow) -> str:
    return f"{_time(window.start)} ~ {_time(window.end)}"


class _Flow:
    def __init__(
        self, request: Request, desk: ClinicDesk | Partner, agenda: Agenda, inquiry: _Inquiry
    ):
        self.request, self.desk, self.agenda, self.inquiry = request, desk, agenda, inquiry
        self.partner = desk if isinstance(desk, Partner) else None
        self.owner = inquiry.closed.scope
        self.store = request.state.operations
        self.book_id = uuid5(inquiry.phone.operation_id, "clinic:book")
        self.calendar_id = uuid5(inquiry.phone.operation_id, "clinic:calendar")

    def _action(self, operation_id: UUID, tool: str, **arguments) -> Action:
        return Action(
            operation_id=operation_id,
            task_id=self.inquiry.closed.task_id,
            scope=self.owner.model_copy(update={"account_id": self.agenda.account}),
            tool_name=tool,
            arguments=arguments,
            expected_revision=str(self.inquiry.receipt.revision),
        )

    def _step(self, stage: str, title: str, message: str, details=(), *buttons) -> _Step:
        """버튼은 (이름, 표시, 모양, 처리)로 받는다. 단계가 바뀌면 카드 ID도 바뀐다."""
        key = f"clinic:{stage}:{self.inquiry.receipt.revision}"
        if self.partner:
            key += ":" + self.partner.terms
        card = Card(
            id=uuid5(self.inquiry.closed.run_id, key),
            kind="booking",
            title=title,
            message=message,
            details=[f"예약처: {self.inquiry.destination}", *details],
            actions=[
                Button(action=name, label=label, style=style) for name, label, style, _ in buttons
            ],
        )
        return _Step(card, {name: run for name, _, _, run in buttons})

    async def _source(
        self, slots: tuple[TimeWindow, ...]
    ) -> tuple[AgendaEntry | None, tuple[TimeWindow, ...]]:
        """문의할 때와 같은 버전의 원본과, 아직 다른 일정과 겹치지 않는 시간."""
        try:
            item, events = await self.agenda.context(self.inquiry.receipt.calendar_id, slots)
        except ResourceReadError as exc:
            if exc.code == "not_found":
                return None, ()
            raise
        return item, self._free(item, events, slots)

    def _free(
        self, item: AgendaEntry, events: tuple[CalendarEvent, ...], slots: tuple[TimeWindow, ...]
    ) -> tuple[TimeWindow, ...]:
        source = self.inquiry.receipt
        if item.revision != source.revision:
            return ()
        others = [e for e in events if e.event_id != str(source.calendar_id)]
        return available_windows(slots, others, _now())

    async def _settle(self, action: Action) -> None:
        """외부 변경이 없는 선택만 기록한다."""
        claim = await self.store.try_claim(action)
        if isinstance(claim, ExecutionClaim):
            await self.store.record_result(
                claim, ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.SUCCEEDED)
            )

    async def steps(self) -> list[_Step]:
        slots = self.inquiry.slots
        bookings = {
            slot: self._action(
                self.book_id,
                "book_clinic",
                choice="book",
                **({"terms": self.partner.terms} if self.partner else {}),
                clinic=self.inquiry.reservation(slot).clinic_ref,
                source=str(self.inquiry.receipt.calendar_id),
                window=_json(slot),
            )
            for slot in slots
        }
        decline = self._action(self.book_id, "book_clinic", choice="decline")
        chosen = await self.store.lookup_choice(decline, *bookings.values())
        if chosen is None:
            return await self._offers(bookings, decline)
        action, saved = chosen
        if action == decline:
            return []
        slot = next(slot for slot, booking in bookings.items() if booking == action)
        reservation = self.inquiry.reservation(slot)
        if self.partner:
            proof = await self.partner.exchange(self.book_id, slot, submit=False)
            receipt = (
                ClinicReceipt(
                    receipt_id=proof.receipt_id,
                    operation_id=self.book_id,
                    booking=reservation,
                    status=proof.status,
                    version=1,
                    recorded_at=proof.recorded_at,
                )
                if proof
                else None
            )
        else:
            receipt = await self.desk.receipt(self.owner, self.book_id)
        if receipt is None:
            if isinstance(saved, ToolResult) and saved.data == _NOT_SENT:
                return [
                    self._step(
                        "book-unsent",
                        "예약을 요청하지 않았어요",
                        "요청하기 직전에 일정이 바뀌었거나 시간이 지났거나, 일정을 확인하지 못했어요. "
                        "캘린더를 확인해 주세요.",
                        [f"요청하려던 시간: {_span(slot)}"],
                    )
                ]
            # 결과까지 받은 뒤 예약처 기록이 지워졌으면 시험 자료를 비운 것이다.
            if self.partner and _applied(saved):
                return [
                    self._step(
                        "book-recheck",
                        "예약 확정 · 재조회 대기",
                        "예약처의 최신 상태를 확인할 수 없어요. 다시 예약하거나 일정을 바꾸지 않았어요.",
                        [f"확정 시간 · {_span(slot)}"],
                    )
                ]
            if not self.partner and (_applied(saved) or _failed(saved)):
                return []
            return [
                self._step(
                    "book-unknown",
                    "예약 결과를 확인하지 못했어요",
                    "예약을 다시 요청하지 않았어요. 일정도 바꾸지 않았어요. 예약처에 확인해 주세요.",
                    [f"요청한 시간: {_span(slot)}"],
                )
            ]
        if receipt.operation_id != self.book_id or receipt.booking != reservation:
            raise ResourceReadError("incomplete")
        if receipt.status == "declined":
            return [
                self._step(
                    "book-declined",
                    "예약하지 못했어요",
                    "예약처가 이 시간을 받을 수 없다고 했어요. 일정은 바꾸지 않았어요.",
                    [f"요청한 시간: {_span(slot)}"],
                )
            ]
        if self.inquiry.checkup or (self.partner and not self.inquiry.move):
            return [
                self._step(
                    "book-confirmed",
                    "예약이 확정됐어요",
                    "캘린더에 새 일정을 추가하지 않았어요.",
                    [f"확정 시간: {_span(slot)}"],
                )
            ]
        if self.partner:
            return [await self._google_step(self.partner, slot, receipt)]
        return [await self._calendar(slot, receipt)]

    async def _offers(self, bookings: dict[TimeWindow, Action], decline: Action) -> list[_Step]:
        item, free = await self._source(self.inquiry.slots)
        close = partial(self._settle, decline)
        if self.partner:
            if (
                not item
                or not item.inquiry
                or (not self.inquiry.move and not self.inquiry.checkup)
                or not self.partner.eligible(item.inquiry.phone_number, _now())
            ):
                return []
            try:
                free = tuple(
                    [
                        slot
                        for slot in free
                        if await self.partner.current(self.inquiry.receipt.periods.original, slot)
                    ]
                )
            except ResourceReadError:
                return [
                    self._step(
                        "offline",
                        "일정을 확인할 수 없어요",
                        "Google 캘린더 연결을 확인해 주세요. 예약을 요청하지 않았어요.",
                    )
                ]
        if not free:
            return [
                self._step(
                    "stale",
                    "이 시간으로는 예약할 수 없어요",
                    "문의한 뒤 일정이 바뀌었거나, 겹치는 일정이 생겼거나, 시간이 지났어요.",
                    [f"안내받은 시간: {_span(slot)}" for slot in self.inquiry.slots],
                    ("clinic_decline", "닫기", "secondary", close),
                )
            ]
        original = self.inquiry.receipt.periods.original
        steps = []
        for slot in free:
            book = partial(self._book, bookings[slot], self.inquiry.reservation(slot))
            details = [f"예약할 시간: {_span(slot)}"]
            if original:
                details.insert(0, f"지금 예약: {_span(original)}")
            if self.partner:
                details.append("전달 항목 · 이름" if original else "전달 항목 · 이름과 생년월일")
                message = (
                    "선택한 시간으로만 예약처에 변경을 요청해요. Google 일정 변경은 따로 물어봐요."
                    if original
                    else "선택한 시간으로만 예약처에 요청해요. 일정을 추가하지 않아요."
                )
            else:
                message = "시험용 예약처에 예약을 요청해요. " + (
                    "캘린더에 새 일정을 추가하지 않아요."
                    if self.inquiry.checkup
                    else "일정 반영은 따로 물어봐요."
                )
            steps.append(
                self._step(
                    f"offer:{_json(slot)}",
                    f"{item.title}, 이 시간으로 {'옮길까요' if original else '예약할까요'}?",
                    message,
                    details,
                    ("clinic_book", "예약 요청", "primary", book),
                    ("clinic_decline", "예약 안 함", "secondary", close),
                )
            )
        return steps

    async def _book(self, action: Action, reservation: Reservation) -> None:
        claim = await self.store.try_claim(action)
        if not isinstance(claim, ExecutionClaim):
            return  # 이미 선점한 시도다. 다음 조회에서 저장된 결과와 예약처의 기록만 읽는다.
        outcome, data = ToolOutcome.FAILED, _NOT_SENT
        slots = (reservation.window,)
        if self.partner:
            # 외부 통신은 일정 잠금 없이 한다. 발송 직전에 원본, 시간, 동의 대상을 다시 확인한다.
            try:
                original = self.inquiry.receipt.periods.original
                if await self.partner.current(original, reservation.window):
                    item, free = await self._source(slots)
                    if (
                        item
                        and free
                        and item.inquiry
                        and self.partner.eligible(item.inquiry.phone_number, _now())
                    ):
                        outcome, data = ToolOutcome.UNKNOWN, {}
                        proof = await self.partner.exchange(
                            self.book_id, reservation.window, submit=True
                        )
                        if proof:
                            outcome = (
                                ToolOutcome.SUCCEEDED
                                if proof.status == "confirmed"
                                else ToolOutcome.FAILED
                            )
            except ResourceReadError:
                pass
            await self.store.record_result(
                claim, ToolResult(operation_id=action.operation_id, outcome=outcome, data=data)
            )
            return
        try:
            # 카드를 만든 뒤나 선점하는 동안 바뀐 일정으로 예약하지 않게 잠금 안에서 다시 확인한다.
            async with self.agenda.locked_context(reservation.source_id, slots) as current:
                if self._free(*current, slots):
                    outcome, data = ToolOutcome.UNKNOWN, {}
                    receipt = await self.desk.book(self.book_id, reservation)
                    confirmed = receipt.status == "confirmed"
                    outcome = ToolOutcome.SUCCEEDED if confirmed else ToolOutcome.FAILED
        except (ResourceReadError, OSError):
            pass  # outcome에는 끊기기 전까지 확인한 사실이 남아 있다.
        # 일정 쓰기가 잠금을 기다리며 연결을 모두 쓸 수 있어, 잠금을 푼 뒤에 결과를 저장한다.
        await self.store.record_result(
            claim, ToolResult(operation_id=action.operation_id, outcome=outcome, data=data)
        )

    async def _google_step(
        self, partner: Partner, slot: TimeWindow, receipt: ClinicReceipt
    ) -> _Step:
        ref = partner.binding.google
        original = self.inquiry.receipt.periods.original
        if not ref or not original:
            raise ResourceReadError("incomplete")
        save = Action(
            operation_id=self.calendar_id,
            task_id=self.inquiry.closed.task_id,
            scope=self.owner.model_copy(update={"account_id": ref.account_id}),
            expected_revision=ref.etag,
            tool_name="update_calendar_event",
            arguments={"event_id": ref.event_id, "changes": _json(slot)},
        )
        skip = self._action(self.calendar_id, "skip_google_move", terms=partner.terms)
        stage = f"{receipt.receipt_id}:{receipt.version}"
        when = [f"기존 시간 · {_span(original)}", f"확정 시간 · {_span(slot)}"]
        chosen = await self.store.lookup_choice(skip, save)
        if chosen:
            if chosen[0] == skip:
                return self._step(
                    "kept:" + stage, "예약 확정", "Google 일정은 그대로 뒀어요.", when
                )
            if await partner.applied(save):
                return self._step(
                    "moved:" + stage,
                    "예약과 일정 변경을 확인했어요",
                    "Google 캘린더에서 승인한 일정의 변경 결과를 확인했어요.",
                    when,
                )
            return self._step(
                "unverified:" + stage,
                "예약 확정 · 일정 반영 미확인",
                "Google 캘린더를 확인해 주세요. 다시 전화하거나 예약을 요청하지 않아요.",
                when,
            )

        async def change() -> None:
            claim = await self.store.try_claim(save)
            if not isinstance(claim, ExecutionClaim):
                return
            outcome = ToolOutcome.FAILED
            try:
                item, available = await self._source((slot,))
                if (
                    item
                    and item.inquiry
                    and available
                    and partner.eligible(item.inquiry.phone_number, _now())
                    and await partner.current(original, slot)
                ):
                    outcome = ToolOutcome.UNKNOWN
                    if await partner.applied(save, submit=True):
                        outcome = ToolOutcome.SUCCEEDED
            except ResourceReadError:
                pass
            await self.store.record_result(
                claim, ToolResult(operation_id=save.operation_id, outcome=outcome)
            )

        try:
            item, available = await self._source((slot,))
            fresh = (
                item
                and item.inquiry
                and available
                and partner.eligible(item.inquiry.phone_number, _now())
                and await partner.current(original, slot)
            )
        except ResourceReadError:
            fresh = False
        if not fresh:
            return self._step(
                "conflict:" + stage,
                "예약 확정 · 일정 변경 보류",
                "원본 버전과 빈 시간을 확인하지 못해 Google 일정을 변경하지 않았어요.",
                when,
            )
        return self._step(
            "google:" + stage,
            "예약 확정 · 기존 일정을 옮길까요?",
            "Google 캘린더에서 이 예약의 시간만 바꿔요. 다른 일정은 그대로 둬요.",
            when,
            ("clinic_calendar", "Google 일정 옮기기", "primary", change),
            ("clinic_skip", "일정 유지", "secondary", partial(self._settle, skip)),
        )

    async def _calendar(self, slot: TimeWindow, receipt: ClinicReceipt) -> _Step:
        source, move = self.inquiry.receipt, self.inquiry.move
        event_id = source.calendar_id if move else uuid5(self.calendar_id, "event")
        proof = {"receipt": str(receipt.receipt_id), "version": receipt.version}
        save = self._action(
            self.calendar_id,
            "save_clinic_booking",
            choice="save",
            event_id=str(event_id),
            window=_json(slot),
            **proof,
        )
        skip = self._action(self.calendar_id, "save_clinic_booking", choice="skip", **proof)
        when = f"확정한 시간: {_span(slot)}"
        kept = "원래 일정은 그대로예요." if move else "일정을 추가하지 않았어요."
        stage = f"{receipt.receipt_id}:{receipt.version}"

        chosen = await self.store.lookup_choice(skip, save)
        if chosen and chosen[0] == skip:
            return self._step(f"skipped:{stage}", "예약을 확정했어요", kept, [when])
        if chosen and (_applied(chosen[1]) or await self._written(event_id, slot)):
            return self._step(
                f"saved:{stage}",
                "예약과 일정을 모두 확인했어요",
                "일정을 새 시간으로 옮겼어요."
                if move
                else "일정을 추가했어요. 마감은 그대로 두었어요.",
                [when],
            )

        # act가 같은 요청 안에서 예약처 기록을 다시 읽은 뒤에만 실행한다.
        write = partial(self._save, save, event_id, slot)
        _, free = await self._source((slot,))
        if chosen:
            if _failed(chosen[1]) or not free:
                return self._step(
                    f"unsaved:{stage}",
                    "예약은 확정했지만 일정은 확인이 필요해요",
                    "일정이 바뀌었거나 겹쳐서 반영하지 못했을 수 있어요. 캘린더를 확인해 주세요.",
                    [when],
                )
            return self._step(
                f"retry:{stage}",
                "일정에 아직 반영되지 않았어요",
                "예약은 확정됐어요. 다시 눌러도 일정은 한 번만 바뀌어요.",
                [when],
                ("clinic_calendar", "일정에 다시 반영", "primary", write),
            )
        dismiss = partial(self._settle, skip)
        if not free:
            return self._step(
                f"blocked:{stage}",
                "예약은 확정했지만 일정에 넣을 수 없어요",
                "그사이 일정이 바뀌었거나 겹치는 일정이 생겼어요. 캘린더를 확인해 주세요.",
                [when],
                ("clinic_skip", "닫기", "secondary", dismiss),
            )
        details = [when]
        if move:
            details.append(f"지금 일정: {_span(source.periods.original)}")
        return self._step(
            f"confirmed:{stage}",
            "예약을 확정했어요. 일정도 옮길까요?"
            if move
            else "예약을 확정했어요. 일정에 추가할까요?",
            "이 일정의 시간만 바꾸고 다른 일정은 그대로 둬요."
            if move
            else "새 일정으로 추가하고 마감은 그대로 둬요.",
            details,
            ("clinic_calendar", "일정 옮기기" if move else "일정에 추가", "primary", write),
            ("clinic_skip", "일정은 그대로 두기", "secondary", dismiss),
        )

    async def _written(self, event_id: UUID, slot: TimeWindow) -> bool:
        try:
            item = await self.agenda.get(event_id)
        except ResourceReadError as exc:
            if exc.code == "not_found":
                return False
            raise
        return item.revision == self.calendar_id and item.window == slot

    async def _save(self, action: Action, event_id: UUID, slot: TimeWindow) -> None:
        claim = await self.store.try_claim(action)
        first = isinstance(claim, ExecutionClaim)
        if not first and (_applied(claim) or _failed(claim)):
            return
        source = self.inquiry.receipt
        try:
            await self.agenda.book(
                source.calendar_id,
                source.revision,
                slot,
                event_id=event_id,
                revision=self.calendar_id,
            )
            # 저장 응답이 아니라 다시 읽은 원본으로 성공을 판단한다.
            done = await self._written(event_id, slot)
            outcome = ToolOutcome.SUCCEEDED if done else ToolOutcome.UNKNOWN
        except AgendaConflict:
            outcome = ToolOutcome.FAILED
        except ResourceReadError:
            outcome = ToolOutcome.UNKNOWN
        if outcome != ToolOutcome.FAILED:
            self.request.state.storage.evidence_changed(self.owner)
        if first:
            await self.store.record_result(
                claim, ToolResult(operation_id=action.operation_id, outcome=outcome)
            )
        elif outcome == ToolOutcome.SUCCEEDED:
            await self.store.record_verification(
                action,
                Verification(
                    operation_id=action.operation_id, verdict=Verdict.APPLIED, checked_at=_now()
                ),
            )


async def _steps(request: Request) -> list[_Step]:
    desk = _desk(request)
    if desk is None:
        return []
    if request.state.operations is None:
        # 이미 확정한 예약이 있을 수 있어, 없는 것처럼 숨기지 않고 다시 시도하게 한다.
        raise ResourceReadError("unavailable")
    agenda = Agenda(request.state.storage.store, request.state.scope)
    steps = []
    for closed in await completed_checks(request):
        if inquiry := await _inquiry(request, agenda, closed):
            if isinstance(desk, Partner) and not desk.matches(
                closed.scope,
                inquiry.receipt.calendar_id,
                inquiry.receipt.revision,
                inquiry.destination,
                inquiry.move,
            ):
                continue
            steps.extend(await _Flow(request, desk, agenda, inquiry).steps())
    return steps


async def cards(request: Request) -> list[Card]:
    async with _safe():
        return [step.card for step in await _steps(request)]


async def act(request: Request, command: Command) -> None:
    """화면을 만들 때와 같은 검사를 다시 거쳐, 지금도 보여 줄 수 있는 버튼만 실행한다."""
    async with _safe():
        for step in await _steps(request):
            if step.card.id == command.target_id and command.action in step.run:
                await step.run[command.action]()
                return
        raise HTTPException(409, "예약 상태가 바뀌었어요. 새로고침해 주세요.")
