"""명시적으로 연결한 Google 기본 캘린더. 접근 토큰은 서버 메모리에만 둔다."""

import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from app.contracts.widget import WidgetCandidate, WidgetUnavailable

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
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


def _instant(value: dict, zone: ZoneInfo) -> datetime:
    if "date" in value:
        return datetime.combine(date.fromisoformat(value["date"]), time.min, zone)
    result = datetime.fromisoformat(value["dateTime"])
    if result.tzinfo is None:
        result = result.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return result.astimezone(zone)


def _parse(event: dict, zone: ZoneInfo) -> Appointment:
    start = _instant(event["start"], zone)
    end = _instant(event["end"], zone)
    if end <= start:
        raise ValueError
    return Appointment(
        id="event_" + hashlib.sha256(event["id"].encode()).hexdigest(),
        revision=hashlib.sha256(event["etag"].encode()).hexdigest(),
        title=(event.get("summary") or "").strip()[:500] or "제목 없는 일정",
        body="\n".join(filter(None, (event.get("location"), event.get("description"))))[:100_000],
        start=start,
        end=end,
        all_day="date" in event["start"],
    )


@dataclass
class CalendarSession:
    access: SecretStr = field(repr=False)
    zone: ZoneInfo
    expires_at: datetime
    next_read: datetime | None = None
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
        params = {
            "timeMin": start.isoformat(),
            "timeMax": (start + timedelta(days=1)).isoformat(),
            "timeZone": self.zone.key,
            "singleEvents": "true",
            "orderBy": "startTime",
            "fields": "nextPageToken,items(id,etag,status,summary,location,description,start,end)",
        }
        events = {}
        self.events = None
        try:
            async with asyncio.timeout(8):
                for _ in range(10):
                    # 공유 HTTP 클라이언트에 남은 쿠키는 요청에 합치지 않는다.
                    request = httpx.Request(
                        "GET",
                        EVENTS,
                        params=params,
                        headers={"Authorization": f"Bearer {self.access.get_secret_value()}"},
                    )
                    response = await http.send(request, follow_redirects=False)
                    if response.status_code in (401, 403):
                        self.expires_at = now
                    response.raise_for_status()
                    data = response.json()
                    for raw in data["items"]:
                        if raw["status"] != "cancelled":
                            event = _parse(raw, self.zone)
                            events[event.id] = event
                    if not data.get("nextPageToken"):
                        self.events = tuple(events.values())
                        return
                    params["pageToken"] = data["nextPageToken"]
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        raise WidgetUnavailable
