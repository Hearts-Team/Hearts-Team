"""Google Calendar 기본 캘린더를 BookingCalendar의 CalendarSnapshot으로 읽는다.

- 조회만 한다. 일정 변경(update·create·verify)은 버전 조건(If-Match)을 붙여 다음 단계에서 더한다.
- 계정마다 접근 토큰을 돌려주는 함수를 받는다. 내 PC의 GoogleToken이든 앱이 보낸 토큰이든 같다.
- 실패는 빈 일정과 구분해 ResourceReadError로 알린다. Google 응답 본문은 담지 않는다.
- 취소된 일정은 빼고, 반복 일정은 한 번씩 펼친다. revision에는 etag를 쓴다.
"""

from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, time
from inspect import isawaitable
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

from app.contracts import Scope
from app.contracts.notification import CalendarEvent, CalendarSnapshot, TimeWindow
from app.contracts.operations import ResourceReadError

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
MAX_PAGES = 10
UNTITLED = "(제목 없음)"

TokenSource = Callable[[], str | Awaitable[str]]


class GoogleCalendar:
    """계정 ID별 토큰으로 기본 캘린더를 읽는다. 등록하지 않은 계정은 not_found다."""

    def __init__(
        self,
        accounts: Mapping[UUID, TokenSource],
        *,
        http: httpx.AsyncClient | None = None,
        zone: str = "Asia/Seoul",
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._accounts = dict(accounts)
        self._http = http or httpx.AsyncClient(timeout=15)
        self._zone = ZoneInfo(zone)
        self._now = now

    async def list_events(self, scope: Scope, period: TimeWindow) -> CalendarSnapshot:
        if scope.account_id is None or scope.account_id not in self._accounts:
            raise ResourceReadError("not_found")
        token = await _token(self._accounts[scope.account_id])
        params = {
            "timeMin": period.start.isoformat(),
            "timeMax": period.end.isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": "250",
            "timeZone": self._zone.key,
        }
        items: list[dict] = []
        for _ in range(MAX_PAGES):
            data = await self._get(token, params)
            items += data.get("items", [])
            if not (page := data.get("nextPageToken")):
                break
            params["pageToken"] = page
        else:
            # 일부만 읽은 목록을 빈 시간으로 오해하지 않게 한다.
            raise ResourceReadError("incomplete")
        events = tuple(e for item in items if (e := self._event(item)) is not None)
        return CalendarSnapshot(
            account_id=scope.account_id,
            synced_at=self._now(),
            period=period,
            events=events,
        )

    async def _get(self, token: str, params: dict[str, str]) -> dict:
        try:
            response = await self._http.get(
                EVENTS, params=params, headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError:
            raise ResourceReadError("unavailable") from None
        if response.status_code in (401, 403):
            raise ResourceReadError("revoked")
        if response.status_code == 404:
            raise ResourceReadError("not_found")
        if response.status_code != 200:
            raise ResourceReadError("unavailable")
        try:
            return response.json()
        except ValueError:
            raise ResourceReadError("unavailable") from None

    def _event(self, item: dict) -> CalendarEvent | None:
        if item.get("status") == "cancelled" or not item.get("id") or not item.get("etag"):
            return None
        start, end = self._when(item.get("start")), self._when(item.get("end"))
        if start is None or end is None or end <= start:
            return None
        return CalendarEvent(
            event_id=item["id"],
            revision=item["etag"],
            title=(item.get("summary") or "").strip() or UNTITLED,
            window=TimeWindow(start=start, end=end),
        )

    def _when(self, value: dict | None) -> datetime | None:
        if not value:
            return None
        try:
            if "dateTime" in value:
                moment = datetime.fromisoformat(value["dateTime"])
                return moment if moment.tzinfo else moment.replace(tzinfo=self._zone)
            if "date" in value:
                # 종일 일정은 이 캘린더 시간대의 자정부터 다음 날 자정 전까지다.
                return datetime.combine(date.fromisoformat(value["date"]), time(), self._zone)
        except ValueError:
            return None
        return None


async def _token(source: TokenSource) -> str:
    try:
        value = source()
        if isawaitable(value):
            value = await value
    except Exception:
        # 토큰 오류 메시지에 비밀값이 섞이지 않게 사유 코드만 남긴다.
        raise ResourceReadError("revoked") from None
    return value
