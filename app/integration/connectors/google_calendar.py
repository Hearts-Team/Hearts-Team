"""Google Calendar 기본 캘린더를 BookingCalendar의 CalendarSnapshot으로 읽는다.

- list_events: 기간 안 일정을 읽는다.
- update: 승인 당시 버전(etag)이 그대로일 때만 시작·종료를 바꾼다. 쓰기 요청 자체에 If-Match를
  붙이고 자동 재전송하지 않는다. 전송 뒤 응답을 잃으면 unknown으로 돌려 verify에 맡긴다.
- verify: 같은 계정의 같은 일정을 읽기만 하고 시작·종료·버전과 계정·일정 ID를 근거로 남긴다.
- create: 신규 일정은 이번 시연 범위가 아니어서 쓰지 않고 실패로 돌려준다.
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

from app.contracts import Action, Scope, ToolOutcome, ToolResult, Verdict, Verification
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
        token = await self._account_token(scope)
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

    async def update(self, action: Action) -> ToolResult:
        def result(outcome: ToolOutcome, error: str | None = None, data=None) -> ToolResult:
            return ToolResult(
                operation_id=action.operation_id, outcome=outcome, error=error, data=data or {}
            )

        try:
            event_id, window = _change(action)
            token = await self._account_token(action.scope)
        except (ValueError, ResourceReadError):
            return result(ToolOutcome.FAILED, "변경할 수 없는 요청")
        url = f"{EVENTS}/{event_id}"
        headers = {"Authorization": f"Bearer {token}"}
        # 1) 승인 당시 버전인지 먼저 읽는다. 다르면 쓰지 않는다.
        try:
            current = await self._http.get(url, headers=headers)
        except httpx.HTTPError:
            return result(ToolOutcome.FAILED, "원본 조회 실패")
        try:
            body = current.json() if current.status_code == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return result(ToolOutcome.FAILED, "원본 조회 실패")
        if body.get("etag") != action.expected_revision:
            return result(ToolOutcome.FAILED, "승인 이후 일정이 바뀜")
        body["start"] = {"dateTime": window.start.isoformat()}
        body["end"] = {"dateTime": window.end.isoformat()}
        # 2) 쓰기 요청 자체에도 같은 버전 조건을 건다. 사이에 바뀌면 Google이 412로 거절한다.
        try:
            response = await self._http.put(
                url, json=body, headers=headers | {"If-Match": action.expected_revision}
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return result(ToolOutcome.FAILED, "전송 전 연결 실패")
        except httpx.HTTPError:
            return result(ToolOutcome.UNKNOWN, "응답 유실")
        if response.status_code == 200:
            try:
                return result(ToolOutcome.SUCCEEDED, data=self._evidence(action, response.json()))
            except ValueError:
                return result(ToolOutcome.UNKNOWN, "응답 해석 실패")
        if response.status_code == 412:
            return result(ToolOutcome.FAILED, "승인 이후 일정이 바뀜")
        if response.status_code < 500:
            return result(ToolOutcome.FAILED, "변경 거부")
        return result(ToolOutcome.UNKNOWN, "반영 여부 불분명")

    async def verify(self, action: Action) -> Verification:
        def result(verdict: Verdict, reason: str | None = None, evidence=None) -> Verification:
            return Verification(
                operation_id=action.operation_id,
                verdict=verdict,
                checked_at=self._now(),
                evidence=evidence or {},
                reason=reason,
            )

        try:
            event_id, window = _change(action)
            token = await self._account_token(action.scope)
        except (ValueError, ResourceReadError):
            return result(Verdict.UNKNOWN, "원본을 조회할 수 없음")
        try:
            response = await self._http.get(
                f"{EVENTS}/{event_id}", headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError:
            return result(Verdict.UNKNOWN, "원본 조회 실패")
        try:
            body = response.json() if response.status_code == 200 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return result(Verdict.UNKNOWN, "원본 조회 실패")
        evidence = self._evidence(action, body)
        if "start" not in evidence or "end" not in evidence:
            return result(Verdict.UNKNOWN, "원본 시각을 읽을 수 없음", evidence)
        actual = TimeWindow(start=evidence["start"], end=evidence["end"])
        if actual == window:
            return result(Verdict.APPLIED, evidence=evidence)
        if evidence.get("revision") == action.expected_revision:
            return result(Verdict.NOT_APPLIED, evidence=evidence)
        return result(Verdict.UNKNOWN, "승인 이후 다른 변경이 있어 판정할 수 없음", evidence)

    async def create(self, action: Action) -> ToolResult:
        return ToolResult(
            operation_id=action.operation_id, outcome=ToolOutcome.FAILED, error="신규 일정 미지원"
        )

    async def _account_token(self, scope: Scope) -> str:
        if scope.account_id is None or scope.account_id not in self._accounts:
            raise ResourceReadError("not_found")
        return await _token(self._accounts[scope.account_id])

    def _evidence(self, action: Action, body: dict) -> dict:
        """판정에 쓴 값만 남긴다. 제목·설명·참석자는 복사하지 않는다."""
        evidence = {
            "account_id": str(action.scope.account_id),
            "event_id": str(body.get("id") or action.arguments.get("event_id")),
            "revision": body.get("etag"),
        }
        start, end = self._when(body.get("start")), self._when(body.get("end"))
        if start is not None and end is not None and start < end:
            evidence |= {"start": start.isoformat(), "end": end.isoformat()}
        return evidence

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


def _change(action: Action) -> tuple[str, TimeWindow]:
    """승인된 일정 변경 인자만 받는다: 일정 ID와 시작·종료."""
    changes = action.arguments.get("changes")
    event_id = action.arguments.get("event_id")
    if (
        not action.expected_revision
        or set(action.arguments) != {"event_id", "changes"}
        or not isinstance(event_id, str)
        or not event_id.strip()
        or "/" in event_id
        or not isinstance(changes, dict)
    ):
        raise ValueError("invalid_change")
    return event_id, TimeWindow.model_validate(changes)


async def _token(source: TokenSource) -> str:
    try:
        value = source()
        if isawaitable(value):
            value = await value
    except Exception:
        # 토큰 오류 메시지에 비밀값이 섞이지 않게 사유 코드만 남긴다.
        raise ResourceReadError("revoked") from None
    return value


def _check(days: int = 7) -> None:
    """내 PC에서 테스트 계정 캘린더를 실제로 읽어 개수와 시각만 보여 준다. 제목은 출력하지 않는다."""
    from datetime import timedelta
    from uuid import uuid4

    from app.integration.oauth import SECRETS, GoogleToken

    account = uuid4()
    token = GoogleToken.load(token_file=SECRETS / "calendar_token.json")
    start = datetime.now(ZoneInfo("Asia/Seoul")).replace(hour=0, minute=0, second=0, microsecond=0)
    period = TimeWindow(start=start, end=start + timedelta(days=days))
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=account)
    snapshot = asyncio.run(GoogleCalendar({account: token}).list_events(scope, period))
    print(f"{period.start:%m/%d}부터 {days}일 동안 일정 {len(snapshot.events)}건")
    for event in snapshot.events:
        print(f"- {event.window.start:%m/%d %H:%M}–{event.window.end:%H:%M} 버전 {event.revision}")


if __name__ == "__main__":
    import asyncio
    import sys

    from app.integration.oauth import SECRETS, OAuthError, login

    command = sys.argv[1:]
    try:
        if command == ["login"]:
            login(scopes=(READ_SCOPE,), token_file=SECRETS / "calendar_token.json")
        elif command == ["check"]:
            if not (SECRETS / "calendar_token.json").exists():
                sys.exit(
                    "먼저 login을 실행하세요: python -m app.integration.connectors.google_calendar login"
                )
            _check()
        else:
            sys.exit("사용법: python -m app.integration.connectors.google_calendar login|check")
    except (OAuthError, ResourceReadError) as error:
        sys.exit(f"실패: {error}")
