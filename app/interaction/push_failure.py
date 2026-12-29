"""푸시가 접수되지 않은 이유. 전송처의 응답 원문은 담지 않는다."""

import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx


class SendFailed(Exception):
    """전송처가 접수하지 않았다. code에는 known을 거쳤거나 서버가 정한 값만 넣는다.

    outcome은 다음에 할 일이다.
    - retry: 간격을 늘려 다시 보낸다. least는 첫 간격, after는 전송처가 정한 대기다.
    - rejected: 같은 요청은 또 거절되므로 이 기기에는 이 알림을 다시 보내지 않는다.
    - config: 키나 권한이 잘못돼 같은 플랫폼의 모든 전송이 실패한다.
    - unknown: 접수했는지 알 수 없다.
    """

    def __init__(
        self,
        status: int | None = None,
        code: str = "other",
        outcome: str = "retry",
        *,
        least: timedelta = timedelta(seconds=30),
        after: timedelta | None = None,
    ):
        super().__init__(status, code, outcome)
        self.status, self.code, self.outcome = status, code, outcome
        self.least, self.after = least, after


class InvalidDevice(SendFailed):
    """현재 토큰이 해당 앱과 전송 환경에서 유효하지 않다."""

    def __init__(self, status: int | None = None, code: str = "other"):
        super().__init__(status, code, "invalid")


def known(value: object, codes: frozenset[str]) -> str:
    """문서에 있는 오류 코드만 통과시킨다. 응답에 섞인 토큰이나 문구가 로그로 가지 않게 한다."""
    return value if isinstance(value, str) and value in codes else "other"


def retry_after(response: httpx.Response) -> timedelta | None:
    """전송처가 정한 대기. HTTP 표준에 따라 초와 날짜를 모두 읽는다."""
    value = response.headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,9}", value):
        return timedelta(seconds=int(value))
    try:
        return max(parsedate_to_datetime(value) - datetime.now(UTC), timedelta(0))
    except (TypeError, ValueError):
        return None
