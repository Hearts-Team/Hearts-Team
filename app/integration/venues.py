"""소유자별 매장 원본. 매장과 과거 거래만 파일에서 공급하고 예약은 승인 후에만 쓴다."""

import json
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal, Self
from uuid import UUID, uuid4, uuid5

from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field, PositiveInt, model_validator

from app.contracts import Scope
from app.contracts._base import Contract
from app.contracts.agenda import AgendaEntry
from app.core.config import CLARIFICATION_TTL
from app.core.worker import active_turn
from app.integration.agenda import Agenda
from app.integration.notice_times import SEOUL
from app.integration.widget_store import owner_key
from app.runtime.checkpoint import RuntimeStore, Storage

NAMESPACE = ("venue_ledger_v1",)
_TTL_MINUTES = 24 * 60


class Changed(Exception):
    """선택하거나 승인할 때 본 원본을 다시 확인할 수 없다."""


class FixtureRequest(Contract, frozen=True):
    request_id: UUID
    previous_round_id: UUID | None = None
    chat_only: bool = Field(default=False, strict=True)


class Venue(Contract, frozen=True):
    merchant_id: str
    name: str
    location: str
    category: str
    opens: time
    closes: time
    interval_minutes: PositiveInt
    durations: tuple[PositiveInt, ...]
    seats: PositiveInt
    occupied: int = Field(default=0, ge=0)
    walk: dict[str, int]


class Payment(Contract, frozen=True):
    merchant_id: str
    paid_at: AwareDatetime


class Source(Contract, frozen=True):
    round_id: UUID
    event_id: UUID
    revision: UUID


class Slot(Contract, frozen=True):
    merchant_id: str
    merchant: str
    location: str
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    party_size: int = Field(gt=0, strict=True)

    @property
    def label(self) -> str:
        return f"{self.merchant} {self.starts_at:%m/%d %H:%M}~{self.ends_at:%H:%M} · {self.party_size}명"


class Reservation(Slot):
    reservation_id: UUID
    operation_id: UUID
    status: Literal["confirmed"]


class Offer(Contract, frozen=True):
    source: Source
    slot: Slot
    walk_minutes: int
    visits: int
    previous: tuple[Reservation, ...]

    @property
    def slot_id(self) -> UUID:
        return uuid5(self.source.round_id, self.model_dump_json())


class Booking(Contract, frozen=True):
    source: Source
    reservation: Reservation


class CalendarPlan(Contract, frozen=True):
    round_id: UUID
    reservations: tuple[Reservation, ...] = Field(min_length=1)
    remind_at: AwareDatetime | None = None


CalendarRequest = Literal["decline", "events_only"] | AwareDatetime


class Link(Contract, frozen=True):
    """기존 실행이 정리된 뒤 소유자와 원래 승인 결과를 다시 대조할 때만 쓴다."""

    source: Source
    mode: str
    until: AwareDatetime
    rows: tuple[Reservation, ...]
    calendar: CalendarPlan | None = None
    calendar_request: CalendarRequest | None = Field(default=None, exclude_if=lambda v: v is None)

    def description(self) -> str:
        return "\n".join(f"{row.label} · {row.status} · {row.reservation_id}" for row in self.rows)


class ResumeView(Contract, frozen=True):
    stage: Literal["continue", "calendar"]
    message: str


class LedgerView(Contract, frozen=True):
    round_id: UUID
    reservations: tuple[Reservation, ...]
    chat_only: bool = Field(default=False, exclude_if=lambda flag: not flag)


class Ledger(Contract, frozen=True):
    source: FixtureRequest
    chat_key: UUID | None = None
    venues: tuple[Venue, ...]
    payments: tuple[Payment, ...]
    bookings: tuple[Booking, ...] = ()
    links: dict[UUID, Link] = Field(default_factory=dict)

    @property
    def round_id(self) -> UUID:
        return self.source.request_id

    @model_validator(mode="after")
    def check_rows(self) -> Self:
        if len({v.merchant_id for v in self.venues}) != len(self.venues):
            raise ValueError("매장 ID 중복")
        if any(b.source.round_id != self.round_id for b in self.bookings):
            raise ValueError("회차 불일치")
        for key in ("operation_id", "reservation_id"):
            if len({getattr(b.reservation, key) for b in self.bookings}) != len(self.bookings):
                raise ValueError("예약 참조 중복")
        return self

    def view(self) -> LedgerView:
        return LedgerView(
            chat_only=self.source.chat_only,
            round_id=self.round_id,
            reservations=tuple(b.reservation for b in self.bookings),
        )

    def visits(self, now: datetime) -> Counter[str]:
        return Counter(p.merchant_id for p in self.payments if p.paid_at < now)

    def rows(self, source: Source) -> tuple[Reservation, ...]:
        if source.round_id != self.round_id:
            raise Changed
        same = [b for b in self.bookings if b.source.event_id == source.event_id]
        if any(b.source != source for b in same):
            raise Changed
        return tuple(b.reservation for b in same)

    def offers(
        self,
        source: Source,
        event: AgendaEntry,
        now: datetime,
        party_size: int,
        duration_minutes: int,
        *,
        on_date: date | None = None,
    ) -> list[Offer]:
        """원본 제약에 맞는 슬롯만 반환한다. 업종을 나누거나 후보 순위를 정하지 않는다."""
        if (
            event.event_id != source.event_id
            or event.revision != source.revision
            or not event.window
        ):
            raise Changed
        previous = self.rows(source)
        visits = self.visits(now)
        origin = previous[-1] if previous else None
        choices = []
        for venue in self.venues:
            if not visits[venue.merchant_id] or duration_minutes not in venue.durations:
                continue
            if venue.seats - venue.occupied < party_size:
                continue
            walk = 0
            if origin and origin.merchant_id != venue.merchant_id:
                walk = venue.walk.get(origin.merchant_id, -1)
                if walk < 0:
                    continue
            earliest = max(event.window.start, now)
            if origin:
                earliest = max(earliest, origin.ends_at + timedelta(minutes=walk))
            # 날짜를 따로 지정하지 않으면 매장별로 가능한 첫 영업일만 반환한다.
            day = on_date or earliest.astimezone(SEOUL).date()
            last = event.window.end.astimezone(SEOUL).date()
            duration = timedelta(minutes=duration_minutes)
            while day <= last:
                start = datetime.combine(day, venue.opens, SEOUL)
                close = datetime.combine(day, venue.closes, SEOUL)
                if close - start < duration:
                    break
                limit = min(event.window.end, close)
                found = False
                while start + duration <= limit:
                    end = start + duration
                    if (
                        start >= earliest
                        and start > now
                        and not any(
                            b.reservation.starts_at < end and start < b.reservation.ends_at
                            for b in self.bookings
                        )
                    ):
                        slot = Slot(
                            merchant_id=venue.merchant_id,
                            merchant=venue.name,
                            location=venue.location,
                            starts_at=start,
                            ends_at=end,
                            party_size=party_size,
                        )
                        choices.append(
                            Offer(
                                source=source,
                                slot=slot,
                                visits=visits[venue.merchant_id],
                                walk_minutes=walk,
                                previous=previous,
                            )
                        )
                        found = True
                    start += timedelta(minutes=venue.interval_minutes)
                if on_date or found or day == last:
                    break
                day += timedelta(days=1)
        return choices

    def verified(self, offer: Offer, operation_id: UUID) -> Reservation:
        rows = self.rows(offer.source)
        index = len(offer.previous)
        if len(rows) <= index or rows[:index] != offer.previous:
            raise Changed
        row = rows[index]
        if row.operation_id != operation_id or any(
            getattr(row, key) != value for key, value in offer.slot.model_dump().items()
        ):
            raise Changed
        return row

    def calendar_offer(
        self, source: Source, run_id: UUID, mode: str, receipt: Reservation, now: datetime
    ) -> tuple[list[UUID], datetime | None]:
        """예약과 같은 실행의 장부 스냅샷만 일괄 제안에 쓴다."""
        link = self.links.get(run_id)
        if (
            not link
            or link.source != source
            or link.mode != mode
            or (link.until <= now and not link.calendar)
            or link.rows != self.rows(source)
            or not link.rows
            or link.rows[-1] != receipt
            or link.calendar_request == "decline"
            or (link.rows == (receipt,) and link.calendar_request is None and not link.calendar)
            or link.rows[0].starts_at <= now
        ):
            raise Changed
        reminder = link.calendar.remind_at if link.calendar else link.calendar_request
        if not isinstance(reminder, datetime) or not valid_reminder(
            reminder, now, link.rows[0].starts_at
        ):
            reminder = None
        return [row.reservation_id for row in link.rows], reminder

    def plan(
        self, source: Source, references: list[UUID], reminder: datetime | None, now: datetime
    ) -> CalendarPlan:
        rows = tuple(r for r in self.rows(source) if r.reservation_id in references)
        if not rows or len(rows) != len(references) or any(row.starts_at <= now for row in rows):
            raise Changed
        if reminder is not None:
            if not valid_reminder(reminder, now, rows[0].starts_at):
                raise Changed
            reminder = reminder.astimezone(SEOUL)
        return CalendarPlan(round_id=self.round_id, reservations=rows, remind_at=reminder)

    def link(
        self,
        run_id: UUID,
        source: Source,
        mode: str,
        now: datetime,
        calendar: CalendarPlan | None = None,
        calendar_request: CalendarRequest | None = None,
    ) -> Self:
        rows = self.rows(source)
        if not rows:
            raise Changed
        links = {k: v for k, v in self.links.items() if v.until > now or v.calendar}
        until = min(
            (v.until for v in self.links.values() if v.source == source and v.rows == rows),
            default=now + CLARIFICATION_TTL,
        )
        links[run_id] = Link(
            source=source,
            mode=mode,
            until=until,
            rows=rows,
            calendar=calendar,
            calendar_request=calendar_request,
        )
        return self.model_copy(update={"links": links})


def valid_reminder(reminder: datetime, now: datetime, start: datetime) -> bool:
    return (
        reminder.tzinfo is not None
        and not reminder.second
        and not reminder.microsecond
        and now < reminder < start
    )


def history(source: FixtureRequest, now: datetime) -> Ledger:
    data = json.loads(Path(__file__).with_name("venue_data.json").read_text(encoding="utf-8"))
    payments = tuple(
        Payment(
            merchant_id=p["merchant_id"],
            paid_at=now.astimezone(SEOUL) - timedelta(days=p["days_ago"]),
        )
        for p in data["payments"]
    )
    return Ledger(source=source, venues=data["venues"], payments=payments)


class Book:
    """기존 단일 작성자 Runtime 저장소에서 소유자별로 관리한다."""

    def __init__(self, storage: Storage, scope: Scope):
        self.storage = storage
        self.scope = scope
        self.key = owner_key(scope)

    async def read(self, *, agenda: Agenda | None = None) -> Ledger | None:
        store = self.storage.store
        if agenda is not None and isinstance(store, RuntimeStore):
            # 일정 잠금 중 store.aget/aput은 별도 연결을 기다린다. 만료 정리도 이 행을 건너뛰게 한다.
            result = await agenda.edit_connection.execute(
                "SELECT value FROM store WHERE prefix=%s AND key=%s "
                "AND (expires_at IS NULL OR expires_at > clock_timestamp()) FOR UPDATE",
                (NAMESPACE[0], self.key),
            )
            row = await result.fetchone()
            return Ledger.model_validate(row["value"]) if row else None
        row = await store.aget(NAMESPACE, self.key, refresh_ttl=False)
        return Ledger.model_validate(row.value) if row else None

    async def _save(self, ledger: Ledger, *, agenda: Agenda | None = None) -> None:
        store = self.storage.store
        if agenda is None and isinstance(store, RuntimeStore) and active_turn.get():
            # 응답에 붙일 일정 초안·후속 링크도 예약과 같은 실행권 검사 안에서 쓴다.
            async with Agenda.edit(store, self.scope) as edit:
                await self._save(ledger, agenda=edit)
            return
        value = ledger.model_dump(mode="json")
        if agenda is not None and isinstance(store, RuntimeStore):
            # 확인한 장부만 갱신한다. 만료된 행을 다시 만들거나 읽기만으로 기한을 늘리지 않는다.
            result = await agenda.edit_connection.execute(
                "UPDATE store SET value=%s, updated_at=statement_timestamp(), ttl_minutes=%s, "
                "expires_at=statement_timestamp()+make_interval(mins => %s) "
                "WHERE prefix=%s AND key=%s AND (expires_at IS NULL OR expires_at > clock_timestamp())",
                (Jsonb(value), _TTL_MINUTES, _TTL_MINUTES, NAMESPACE[0], self.key),
            )
            if result.rowcount != 1:
                raise Changed
            return
        await store.aput(
            NAMESPACE,
            self.key,
            value,
            index=False,
            ttl=_TTL_MINUTES if store.supports_ttl else None,
        )

    async def seed(
        self, body: FixtureRequest, now: datetime, *, key: UUID | None = None
    ) -> LedgerView:
        async with self.storage.venue_lock:
            current = await self.read()
            if current and current.source.chat_only and current.chat_key != key:
                raise Changed
            if current and current.source == body:
                return current.view()
            if (
                current.round_id if current else None
            ) != body.previous_round_id or body.request_id == body.previous_round_id:
                raise Changed
            ledger = history(body, now)
            if body.chat_only:
                ledger = ledger.model_copy(update={"chat_key": key})
            await self._save(ledger)
            return ledger.view()

    async def current(
        self, source: Source, agenda: Agenda | None = None
    ) -> tuple[Ledger, AgendaEntry]:
        ledger = await self.read(agenda=agenda)
        if not ledger or source.round_id != ledger.round_id:
            raise Changed
        event = await (agenda or Agenda(self.storage.store, self.scope)).get(source.event_id)
        if (
            event.revision != source.revision
            or event.event_id != source.event_id
            or not event.window
        ):
            raise Changed
        ledger.rows(source)
        return ledger, event

    async def reserve(
        self,
        offer: Offer,
        operation_id: UUID,
        clock: Callable[[], datetime],
        stopped: Callable[[], bool],
        *,
        run_id: UUID,
        mode: str,
        previous_run_id: UUID | None = None,
        calendar_request: CalendarRequest | None = None,
    ) -> None:
        async with self.storage.venue_lock, Agenda.edit(self.storage.store, self.scope) as agenda:
            ledger, event = await self.current(offer.source, agenda)
            if any(b.reservation.operation_id == operation_id for b in ledger.bookings):
                ledger.verified(offer, operation_id)
                return
            now = clock().astimezone(SEOUL)
            slot = offer.slot
            minutes = (slot.ends_at - slot.starts_at) // timedelta(minutes=1)
            if (
                offer
                not in ledger.offers(
                    offer.source,
                    event,
                    now,
                    slot.party_size,
                    minutes,
                    on_date=slot.starts_at.astimezone(SEOUL).date(),
                )
                or stopped()
            ):
                raise Changed
            row = Reservation(
                **slot.model_dump(),
                reservation_id=uuid4(),
                operation_id=operation_id,
                status="confirmed",
            )
            booked = Booking(source=offer.source, reservation=row)
            updated = ledger.model_copy(update={"bookings": (*ledger.bookings, booked)})
            previous = ledger.links.get(previous_run_id) if previous_run_id else None
            if (
                calendar_request is None
                and previous
                and previous.source == offer.source
                and previous.mode == mode
                and previous.until > now
                and previous.rows == offer.previous
                and not previous.calendar
            ):
                calendar_request = previous.calendar_request
            await self._save(
                updated.link(run_id, offer.source, mode, now, calendar_request=calendar_request),
                agenda=agenda,
            )

    async def carry_over(
        self,
        previous_run_id: UUID,
        run_id: UUID,
        source: Source,
        rows: tuple[Reservation, ...],
        mode: str,
        now: datetime,
    ) -> None:
        """조회만 한 실행에는 시작할 때 복원한 예약과 그 기한만 넘긴다."""
        async with self.storage.venue_lock:
            ledger, _ = await self.current(source)
            link = ledger.links.get(previous_run_id)
            if (
                not link
                or link.source != source
                or link.mode != mode
                or link.until <= now
                or link.calendar is not None
                or not rows
                or rows != link.rows
                or rows != ledger.rows(source)
            ):
                raise Changed
            await self._save(
                ledger.link(run_id, source, mode, now, calendar_request=link.calendar_request)
            )

    async def remember(
        self,
        source: Source,
        run_id: UUID,
        mode: str,
        now: datetime,
        plan: CalendarPlan | None = None,
        *,
        booking: Reservation | None = None,
    ) -> None:
        async with self.storage.venue_lock:
            ledger, _ = await self.current(source)
            if booking is not None:
                ids, reminder = ledger.calendar_offer(source, run_id, mode, booking, now)
                if plan != ledger.plan(source, ids, reminder, now):
                    raise Changed
                if saved := ledger.links[run_id].calendar:
                    if plan != saved:
                        raise Changed
                    return
            elif plan and plan != ledger.plan(
                source, [row.reservation_id for row in plan.reservations], plan.remind_at, now
            ):
                raise Changed
            await self._save(ledger.link(run_id, source, mode, now, plan))

    async def restore(self, run_id: UUID, now: datetime) -> Link:
        ledger = await self.read()
        link = ledger.links.get(run_id) if ledger else None
        if not link:
            raise KeyError(run_id)
        current, _ = await self.current(link.source)
        if current.links.get(run_id) != link or current.rows(link.source) != link.rows:
            raise Changed
        if link.calendar:
            plan = link.calendar
            if (
                current.plan(
                    link.source, [r.reservation_id for r in plan.reservations], plan.remind_at, now
                )
                != plan
            ):
                raise Changed
        elif link.until <= now:
            raise Changed
        return link
