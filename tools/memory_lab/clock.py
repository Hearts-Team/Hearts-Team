"""제품 코드를 바꾸지 않고 기억의 저장, 선별, 답변에 같은 가상 시각을 쓴다."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, tzinfo
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.memory import conversation, retrieval
from app.runtime import graph


@contextmanager
def virtual_clock(at: datetime) -> Iterator[None]:
    """안에서 실행하는 동안만 바뀐다. 승인 만료, 시간 제한, 소요 시간은 실제 시계를 쓴다."""
    if at.utcoffset() is None:
        raise ValueError("가상 시각에는 시간대가 필요합니다.")

    class Virtual(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return at.astimezone(tz)

    class AnswerDay(datetime):
        """graph는 답변에 적을 날짜만 서울 시각으로 읽고 승인 만료는 UTC로 계산한다."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return at.astimezone(tz) if tz == ZoneInfo("Asia/Seoul") else datetime.now(tz)

    with (
        patch.object(conversation, "datetime", Virtual),
        patch.object(retrieval, "datetime", Virtual),
        patch.object(graph, "datetime", AnswerDay),
    ):
        yield
