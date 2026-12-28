"""모델 호출 없이 현재 상태와 본인이 명시한 선호로 표시 순서만 정한다."""

import re
from datetime import datetime, timedelta

from app.contracts import Memory
from app.contracts.widget import WidgetCandidate

IMMINENT = timedelta(minutes=30)
_PREFERENCE = re.compile(r"우선|먼저|중요|선호|priority|prefer", re.I)
_NEGATIVE = re.compile(r"않|싫|안\s|아니|말아|제외|취소|무시|not\b|never\b|don't", re.I)


def _topics(text: str) -> set[str]:
    words = re.findall(r"[가-힣]+|[a-z]+", text.lower())
    return {
        word
        for raw in words
        if len(word := re.sub(r"(을|를|은|는|이|가|부터|보다)$", "", raw)) >= 2
        and word not in {"오늘", "내일", "항상", "사용자", "나의", "the", "and"}
        and not _PREFERENCE.search(word)
    }


def ordered(
    items: list[WidgetCandidate],
    memories: list[Memory],
    now: datetime,
    *,
    preferred: tuple[str, ...] = (),
) -> tuple[WidgetCandidate, ...]:
    topics = set()
    for memory in memories:
        if (
            memory.about_user
            and _PREFERENCE.search(memory.text)
            and not _NEGATIVE.search(memory.text)
        ):
            topics.update(_topics(memory.text))

    def rank(item: WidgetCandidate):
        if not item.focus or item.completed:
            priority = 6
        elif item.kind == "work" and item.subtitle in ("승인 대기", "답변 대기"):
            priority = 0
        elif item.starts_at and item.starts_at <= now + IMMINENT:
            priority = 1
        elif any(
            word.casefold() in item.title.casefold() for word in preferred
        ) or topics.intersection(_topics(item.title)):
            priority = 2
        elif item.kind == "schedule":
            priority = 3
        elif item.kind == "task":
            priority = 4
        else:
            priority = 5
        return priority, item.starts_at or now

    return tuple(sorted(items, key=rank))
