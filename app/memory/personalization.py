"""명시적 선호와 사용자 피드백 관리."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5
from weakref import WeakValueDictionary

from app.contracts import Memory, PreferenceAnswer

from .extraction import SEOUL, korean_day
from .store import MemoryStore

# 앱의 '오늘의 친해지기' 질문과 같은 글이다. 민감정보를 묻는 질문은 넣지 않는다.
# ID는 uuid5(NAMESPACE_URL, "https://hearts.app/daily/<앱의 질문 이름>")이다.
APPOINTMENT = UUID("76ba0ce4-3273-589f-9e5b-7c659cd1df75")
QUESTIONS: dict[UUID, tuple[str, dict[str, str]]] = {
    APPOINTMENT: ("예약 시간은 언제가 좋아요?", {"first": "오전", "second": "오후"}),
    UUID("08b9c601-0315-5705-b47b-27e4f4531b40"): (
        "약속까지 30분이 비면?",
        {"first": "근처 카페 찾기", "second": "할 일 하나 끝내기"},
    ),
    UUID("0d918748-5cce-5a20-97ca-daf98e0f4795"): (
        "여행 계획은 어디까지?",
        {"first": "시간대별로 꼼꼼하게", "second": "갈 곳 몇 군데만 정하기"},
    ),
    UUID("804bc034-8806-5702-96dd-e871d6f87a52"): (
        "15분을 아낄 수 있다면?",
        {"first": "택시로 시간 아끼기", "second": "대중교통으로 비용 아끼기"},
    ),
    UUID("a35d5f5d-0979-558f-a344-621852fda698"): (
        "보고는 얼마나 자세히?",
        {"first": "결론부터 한 줄로", "second": "근거와 사례까지 자세히"},
    ),
    UUID("c044d875-335e-5b06-b422-062467a6e179"): (
        "중요한 일정은 언제 알려줄까요?",
        {"first": "전날 저녁부터", "second": "출발하기 직전에"},
    ),
    UUID("5f8d4a77-8dfa-519f-b481-28594a29714d"): (
        "저녁 메뉴를 고른다면?",
        {"first": "늘 가던 단골집", "second": "새로 생긴 맛집"},
    ),
    UUID("1cb64171-4be1-5891-81df-cf7522028189"): (
        "할 일이 쌓였을 때는?",
        {"first": "금방 끝나는 일부터", "second": "집중이 필요한 일부터"},
    ),
    UUID("78eed2b3-d599-5c6e-ad1f-42a2af8ee2e3"): (
        "숙소를 고르는 기준은?",
        {"first": "역에서 3분인 작은 방", "second": "멀어도 넓고 조용한 방"},
    ),
    UUID("3e15de79-5069-5c18-a027-6a8b473ec44b"): (
        "비어 있는 주말에는?",
        {"first": "집에서 푹 쉬기", "second": "밖에서 새로운 경험하기"},
    ),
    UUID("9309e7dd-7314-59f2-848f-8daea26470cc"): (
        "물건을 살 때 더 중요한 건?",
        {"first": "비싸도 오래 쓰는 제품", "second": "지금 부담 없는 가격"},
    ),
    UUID("b21c47e3-4df8-5ea1-977d-f19c13d771b2"): (
        "회의는 언제 잡을까요?",
        {"first": "오전에 모아서", "second": "오후에 여유 있게"},
    ),
    UUID("8bc5e978-df61-5a70-86e3-70709ed3df07"): (
        "메시지의 첫인상은?",
        {"first": "짧고 분명하게 본론부터", "second": "따뜻한 안부를 먼저"},
    ),
    UUID("6b5f1ab3-4e87-5a53-b913-122b89557fb7"): (
        "처음 배우는 내용이라면?",
        {"first": "바로 써볼 수 있는 예시", "second": "기본 원리부터 차근차근"},
    ),
    UUID("9e4c6465-1fb7-53c4-b4fd-4795478f5e68"): (
        "추천은 몇 개가 좋을까요?",
        {"first": "가장 좋은 하나만", "second": "세 가지를 비교해서"},
    ),
    UUID("cb5a02e3-6513-5387-8855-3ef4e0ed107d"): (
        "가 보고 싶던 맛집이 전화 예약만 받는대요.",
        {"first": "눈 딱 감고 전화한다", "second": "옆집도 맛집일 거야"},
    ),
}
# 기기의 시계가 서버보다 이만큼 빠른 것까지는 받는다.
CLOCK_SKEW = timedelta(hours=24)

# 한 사용자의 답을 읽고 바꾸는 동안 다른 답이 끼어들지 않게 한다. 이 프로세스 안에서만 공유한다.
_locks = WeakValueDictionary()


class UnknownAnswer(ValueError):
    """표에 없는 질문이나 선택지, 또는 쓸 수 없는 시각이다. 다시 보내도 저장하지 않는다."""


async def remember_answer(
    memories: MemoryStore, answer: PreferenceAnswer, *, now: datetime
) -> bool:
    """질문마다 가장 늦게 고른 답 하나만 남긴다. 저장하거나 지운 것이 있으면 True를 반환한다.

    중간에 실패하면 이전 답과 새 답이 함께 남을 수 있다. 같은 답을 다시 보내면 마저 지운다.
    """
    title, choices = QUESTIONS.get(answer.question_id, ("", {}))
    choice = choices.get(answer.option_id)
    if choice is None or answer.answered_at > now + CLOCK_SKEW:
        raise UnknownAnswer
    try:
        at = answer.answered_at.astimezone(UTC)
    except OverflowError:
        raise UnknownAnswer from None
    day = korean_day(at.astimezone(SEOUL).date())
    prefix = f"balance_game_preference:{answer.question_id}@"
    memory = Memory(
        text=f"'{title}' 질문에 '{choice}'를 고름 ({day}에 답함)",
        source=prefix + at.isoformat(),
        about_user=True,
    )

    def answered(other: Memory) -> datetime:
        return datetime.fromisoformat(other.source.removeprefix(prefix))

    async def load() -> dict[str, Memory]:
        found = await memories.load()
        return {key: other for key, other in found.items() if other.source.startswith(prefix)}

    async with _locks.setdefault((memories.store, memories.namespace), asyncio.Lock()):
        stored = await load()
        changed = False
        # 이미 있는 답을 다시 쓰면 수정 시각이 바뀌어 이 기억을 근거로 만든 제안이 닫힌다.
        if memory not in stored.values():
            # 시각이 같은 다른 답은 먼저 저장한 쪽을 남긴다. 다시 보낸 요청이 결과를 뒤집지 않는다.
            if any(at <= answered(other) for other in stored.values()):
                return False
            # 늦게 올라온 답이 그사이 대화에서 한 말보다 최신으로 보이지 않게 고른 시각으로 정렬한다.
            result = await memories.remember(
                uuid5(answer.question_id, at.isoformat()), [memory], said_at=min(at, now)
            )
            changed = result.count > 0
        # 목록에서 고친 기억은 키가 바뀐다. 읽은 뒤에 고친 이전 답도 남지 않게 다시 읽으며 지운다.
        while older := [key for key, other in stored.items() if answered(other) < at]:
            if len(await memories.forget(older)) != len(older):
                raise RuntimeError("이전 답을 지웠는지 확인하지 못했습니다.")
            changed = True
            stored = await load()
        return changed


async def appointment_hour(memories: MemoryStore) -> int | None:
    """직접 고른 최신 답만 사용한다. 다른 기억이나 수정한 글에서 시간을 추정하지 않는다."""
    prefix = f"balance_game_preference:{APPOINTMENT}@"
    rows = [m for m in (await memories.load()).values() if m.source.startswith(prefix)]
    if not rows:
        return None
    newest = max(rows, key=lambda m: m.source)
    question, choices = QUESTIONS[APPOINTMENT]
    for key, hour in (("first", 10), ("second", 14)):
        if newest.text.startswith(f"'{question}' 질문에 '{choices[key]}'를 고름 ("):
            return hour
    return None
