"""명시적으로 연결한 Google 기본 캘린더. 접근 토큰은 서버 메모리에만 둔다."""

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from app.contracts import TimeWindow
from app.contracts.operations import ResourceReadError
from app.contracts.widget import WidgetCandidate, WidgetUnavailable

from .google_calendar import ListedEvent, list_primary_events

INTERVAL = timedelta(minutes=5)


@dataclass(frozen=True)
class Appointment:
    id: str
    revision: str
    title: str
    body: str
    start: datetime
    end: datetime
    all_day: bool

    def candidate(self, now: datetime) -> WidgetCandidate:
        upcoming = not self.all_day and self.start > now
        label = "종일" if self.all_day else f"{self.start:%H:%M}–{self.end:%H:%M}"
        if not self.all_day and self.start.date() != self.end.date():
            label = f"{self.start:%m/%d %H:%M}–{self.end:%m/%d %H:%M}"
        return WidgetCandidate(
            id=self.id,
            kind="schedule",
            revision=self.revision,
            title=self.title,
            short=self.title if len(self.title) <= 32 else self.title[:31] + "…",
            subtitle=label,
            body=self.body,
            starts_at=self.start if upcoming else None,
            due_at=None if self.all_day else self.start,
            focus=upcoming,
        )


def _appointment(row: ListedEvent, zone: ZoneInfo) -> Appointment:
    event = row.event
    return Appointment(
        id="event_" + hashlib.sha256(event.event_id.encode()).hexdigest(),
        revision=hashlib.sha256(event.revision.encode()).hexdigest(),
        title=event.title[:500],
        body="\n".join(filter(None, (row.location, row.description)))[:100_000],
        start=event.window.start.astimezone(zone),
        end=event.window.end.astimezone(zone),
        all_day=row.all_day,
    )


@dataclass
class CalendarSession:
    access: SecretStr = field(repr=False)
    zone: ZoneInfo
    expires_at: datetime
    next_read: datetime | None = None
    failures: int = 0
    day: date | None = None
    events: tuple[Appointment, ...] | None = field(default=None, repr=False)

    async def refresh(self, http: httpx.AsyncClient, now: datetime) -> None:
        """오늘의 모든 페이지가 정상일 때만 교체한다. 삭제·반복 일정 취소도 함께 반영한다."""
        local = now.astimezone(self.zone)
        if self.day == local.date() and self.next_read and now < self.next_read:
            return
        self.day = local.date()
        self.next_read = now + INTERVAL
        start = datetime.combine(self.day, time.min, self.zone)
        period = TimeWindow(start=start, end=start + timedelta(days=1))
        self.events = None
        try:
            async with asyncio.timeout(8):
                rows = await list_primary_events(
                    http, self.access.get_secret_value(), period, self.zone, details=True
                )
                self.events = tuple(_appointment(row, self.zone) for row in rows)
                self.failures = 0
                return
        except (ResourceReadError, TimeoutError, TypeError) as exc:
            if isinstance(exc, ResourceReadError) and exc.code == "revoked":
                self.expires_at = now
            else:
                # 연속 실패 시 간격을 늘리되 연결의 만료 시각은 연장하지 않는다.
                self.next_read = now + INTERVAL * (2**self.failures)
                self.failures = min(self.failures + 1, 2)
            raise WidgetUnavailable from None
