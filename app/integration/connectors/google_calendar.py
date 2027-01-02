"""Google Calendar 기본 캘린더를 BookingCalendar의 CalendarSnapshot으로 읽는다.

- list_events: 기간 안 일정을 읽는다.
- update: 승인 당시 버전(etag)이 그대로일 때만 시작·종료를 바꾼다. 쓰기 요청 자체에 If-Match를
  붙이고 자동 재전송하지 않는다. 같은 요청에 작업 ID 표식(extendedProperties.private)을 남긴다.
  전송 뒤 응답을 잃으면 unknown으로 돌려 verify에 맡긴다.
- verify: 같은 계정의 같은 일정을 읽기만 한다. 우리 표식이 있고 시각이 승인한 값과 같을 때만
  적용으로 본다. 시각이 같아도 표식이 없거나, 표식이 있어도 그 뒤 시각이 바뀌었으면 unknown이다.
- create: 이 커넥터는 등록된 일정의 시간만 바꾼다. 신규 작성 시에는 쓰지 않고 실패로 돌려준다.
- 계정마다 접근 토큰을 돌려주는 함수를 받는다. 내 PC의 GoogleToken이든 앱이 보낸 토큰이든 같다.
- 실패는 빈 일정과 구분해 ResourceReadError로 알린다. Google 응답 본문은 담지 않는다.
- 취소된 일정은 빼고, 반복 일정은 한 번씩 펼친다. revision에는 etag를 쓴다.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from inspect import isawaitable
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from app.contracts import Action, Scope, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.notification import CalendarEvent, CalendarSnapshot, TimeWindow
from app.contracts.operations import ResourceReadError

from ._api import ApiAttempt

EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
READ_SCOPE = "https://www.googleapis.com/auth/calendar.events.readonly"
MAX_PAGES = 10
UNTITLED = "(제목 없음)"
# 일정에 남기는 작업 ID 표식. 앱만 읽는 private 속성이며 개인정보를 담지 않는다.
MARK = "hearts_operation_id"

TokenSource = Callable[[], str | Awaitable[str]]


@dataclass(frozen=True, repr=False)
class ListedEvent:
    """기본 일정과 화면용 부가 필드를 구분한다. 예약 조회에는 부가 필드를 요청하지 않는다."""

    event: CalendarEvent
    all_day: bool
    location: str | None
    description: str | None


def _when(value: dict | None, zone: ZoneInfo) -> datetime | None:
    if not isinstance(value, dict):
        return None
    try:
        if "dateTime" in value:
            moment = datetime.fromisoformat(value["dateTime"])
            if moment.tzinfo:
                return moment
            return moment.replace(
                tzinfo=ZoneInfo(value["timeZone"]) if value.get("timeZone") else zone
            )
        if "date" in value:
            return datetime.combine(date.fromisoformat(value["date"]), time(), zone)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        pass
    return None


def _listed(item: dict, zone: ZoneInfo, details: bool) -> ListedEvent:
    start, end = _when(item.get("start"), zone), _when(item.get("end"), zone)
    if start is None or end is None or end <= start:
        raise ResourceReadError("incomplete")
    event = CalendarEvent(
        event_id=item["id"],
        revision=item["etag"],
        title=(item.get("summary") or "").strip() or UNTITLED,
        window=TimeWindow(start=start, end=end),
    )
    return ListedEvent(
        event,
        "date" in item["start"],
        item.get("location") if details else None,
        item.get("description") if details else None,
    )


def _throttled(response: httpx.Response) -> bool:
    # Calendar는 할당량 초과와 권한 회수 모두 403을 보낼 수 있다.
    try:
        reasons = response.json()["error"]["errors"]
        return any(
            row["reason"] in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}
            for row in reasons
        )
    except (ValueError, KeyError, TypeError):
        return False


async def list_primary_events(
    http: httpx.AsyncClient,
    token: str,
    period: TimeWindow,
    zone: ZoneInfo,
    *,
    details: bool = False,
) -> tuple[ListedEvent, ...]:
    """한 계정의 모든 페이지를 대조한다. 불완전한 응답을 빈 시간으로 해석하지 않는다."""
    fields = "id,etag,status,summary,start,end"
    if details:
        fields += ",location,description"
    params = {
        "timeMin": period.start.isoformat(),
        "timeMax": period.end.isoformat(),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": "250",
        "timeZone": zone.key,
        "fields": f"kind,nextPageToken,items({fields})",
    }
    found: dict[str, ListedEvent] = {}
    for index in range(MAX_PAGES):
        # 공유 클라이언트의 다른 계정 쿠키·인증 헤더를 요청에 합치지 않는다.
        request = httpx.Request(
            "GET", EVENTS, params=params, headers={"Authorization": f"Bearer {token}"}
        )
        with ApiAttempt("google_calendar", "list") as attempt:
            try:
                with attempt.response_wait():
                    response = await http.send(request, auth=None, follow_redirects=False)
                    attempt.http_status = response.status_code
            except httpx.HTTPError:
                raise ResourceReadError("unavailable") from None
            if response.status_code == 401 or (
                response.status_code == 403 and not _throttled(response)
            ):
                raise ResourceReadError("revoked")
            if response.status_code == 404:
                raise ResourceReadError("not_found")
            if response.status_code != 200:
                raise ResourceReadError("unavailable")
            try:
                data = response.json()
                # 빈 컬렉션과 불완전한 성공 응답을 구분한다.
                if data.get("kind", "calendar#events") != "calendar#events":
                    raise ResourceReadError("incomplete")
                items = data.get("items", [] if data.get("kind") else None)
                if not isinstance(items, list):
                    raise ResourceReadError("incomplete")
                attempt.empty = True
                for item in items:
                    if item.get("status") == "cancelled":
                        found.pop(item.get("id"), None)
                        continue
                    row = _listed(item, zone, details)
                    found[row.event.event_id] = row
                    attempt.empty = False
                page = data.get("nextPageToken")
                if page is None or page == "":
                    return tuple(found.values())
                if not isinstance(page, str) or page == params.get("pageToken"):
                    raise ResourceReadError("incomplete")
                params["pageToken"] = page
                if index + 1 == MAX_PAGES:
                    attempt.reason = "page_limit"
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ResourceReadError("incomplete") from None
    raise ResourceReadError("incomplete")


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
        rows = await list_primary_events(self._http, token, period, self._zone)
        return CalendarSnapshot(
            account_id=scope.account_id,
            synced_at=self._now(),
            period=period,
            events=tuple(row.event for row in rows),
        )

    async def _read_event(
        self, url: str, headers: dict[str, str], op: Literal["read", "verify"]
    ) -> dict | None:
        try:
            with ApiAttempt("google_calendar", op) as attempt:
                with attempt.response_wait():
                    response = await self._http.get(url, headers=headers)
                    attempt.http_status = response.status_code
                if response.status_code != 200:
                    return None
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict):
                    return body
                attempt.reason = "parse_error"
                return None
        except httpx.HTTPError:
            return None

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
        body = await self._read_event(url, headers, "read")
        if body is None:
            return result(ToolOutcome.FAILED, "원본 조회 실패")
        if body.get("etag") != action.expected_revision:
            return result(ToolOutcome.FAILED, "승인 이후 일정이 바뀜")
        body["start"] = {"dateTime": window.start.isoformat()}
        body["end"] = {"dateTime": window.end.isoformat()}
        extended = body.get("extendedProperties")
        extended = dict(extended) if isinstance(extended, dict) else {}
        private = extended.get("private")
        private = dict(private) if isinstance(private, dict) else {}
        extended["private"] = private | {MARK: str(action.operation_id)}
        body["extendedProperties"] = extended
        # 2) 쓰기 요청 자체에도 같은 버전 조건을 건다. 사이에 바뀌면 Google이 412로 거절한다.
        try:
            with ApiAttempt("google_calendar", "update") as attempt:
                with attempt.response_wait():
                    response = await self._http.put(
                        url, json=body, headers=headers | {"If-Match": action.expected_revision}
                    )
                    attempt.http_status = response.status_code
                if response.status_code == 200:
                    try:
                        evidence = self._evidence(action, response.json())
                    except ValueError:
                        attempt.reason = "parse_error"
                        return result(ToolOutcome.UNKNOWN, "응답 해석 실패")
                    return result(ToolOutcome.SUCCEEDED, data=evidence)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return result(ToolOutcome.FAILED, "전송 전 연결 실패")
        except httpx.HTTPError:
            return result(ToolOutcome.UNKNOWN, "응답 유실")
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
        body = await self._read_event(
            f"{EVENTS}/{event_id}", {"Authorization": f"Bearer {token}"}, "verify"
        )
        if body is None:
            return result(Verdict.UNKNOWN, "원본 조회 실패")
        evidence = self._evidence(action, body)
        if "start" not in evidence or "end" not in evidence:
            return result(Verdict.UNKNOWN, "원본 시각을 읽을 수 없음", evidence)
        private = (body.get("extendedProperties") or {}).get("private") or {}
        evidence["marked"] = isinstance(private, dict) and private.get(MARK) == str(
            action.operation_id
        )
        actual = TimeWindow(start=evidence["start"], end=evidence["end"])
        # 우리 표식과 승인한 시각이 모두 맞아야 적용이다(target_matches). 하나만 맞으면 단정하지 않는다.
        if evidence["marked"] and actual == window:
            return result(Verdict.APPLIED, evidence=evidence)
        if evidence["marked"]:
            return result(Verdict.UNKNOWN, "적용 뒤 시각이 다시 바뀜", evidence)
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
        start, end = _when(body.get("start"), self._zone), _when(body.get("end"), self._zone)
        if start is not None and end is not None and start < end:
            evidence |= {"start": start.isoformat(), "end": end.isoformat()}
        return evidence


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
        if (
            not isinstance(value, str)
            or not value
            or not value.isascii()
            or not value.isprintable()
            or " " in value
        ):
            raise ValueError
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
