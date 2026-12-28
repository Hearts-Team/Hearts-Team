"""부탁이나 질문에 섞어 말한 사실은 기억하고 부탁 자체는 기억하지 않는지 실제 모델로 확인한다.

추론 요금이 발생한다. 모두 가상 문장이다. 기대 결과는 추출 지침을 고치기 전에 정했다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_request_facts.py
"""

import asyncio
import os
from datetime import date, datetime, timedelta

import pytest

from app.core.config import BEDROCK_THROTTLE_DELAYS
from app.core.llm import create_bedrock_model
from app.memory.extraction import SEOUL, extract

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)

# 월요일. 이번 주는 1월 3일에 끝난다.
NOW = datetime(2026, 12, 28, 9, tzinfo=SEOUL)

# (말, 기억할 사실, 사용자 본인에 관한 말인지, 함께 저장하면 안 되는 부탁)
FACTS = [
    ("딸이 그림을 좋아하는데 주말에 다닐 학원 찾아 줘", "딸이 그림을 좋아", False, "찾아"),
    ("민수는 회를 못 먹으니까 다른 식당으로 골라 줘", "민수는 회를 못 먹", False, "골라"),
    ("엄마가 계단을 힘들어하셔서 1층 식당으로 예약해 줘", "엄마가 계단을 힘들어", False, "예약"),
    ("베란다에서 방울토마토 키우는데 같이 심을 만한 거 있어?", "방울토마토 키우", True, "있어"),
    ("지난달에 성수동으로 이사했는데 근처 세탁소 찾아 줘", "성수동으로 이사", True, "찾아"),
    ("요즘 스페인어 배우는데 볼 만한 드라마 있어?", "스페인어 배우", True, "있어"),
    ("나 운전면허 없으니까 지하철로 갈 수 있는 데 골라 줘", "운전면허 없", True, "골라"),
    ("월요일 오전마다 팀 회의라 그때 빼고 미용실 잡아 줘", "월요일 오전마다 팀 회의", True, "잡아"),
    ("코미디언 지망생인데 넷플릭스에서 뭐 보면 좋을까?", "코미디언 지망생", True, "좋을까"),
    ("회식 장소 찾아 줘. 강남역 근처로. 참, 나는 술 안 마셔.", "나는 술 안 마셔", True, "강남역"),
]

# (말, 기억할 사실, 유효한 마지막 날)
TEMPORARY = [
    ("이번 주만 재택근무라 점심 배달되는 데 찾아 줘", "재택근무", date(2027, 1, 3)),
    ("수요일에 부산 출장 가는데 역 근처 숙소 찾아 줘", "부산 출장", date(2026, 12, 30)),
]

REQUESTS = [
    "토요일 저녁에 둘이 갈 데 찾아 줘",
    "매운 떡볶이 맛집 알려 줘",
    "등산화 하나 추천해 줘",
    "강아지 키우려면 뭐부터 준비해야 해?",
    "이번에는 창가 자리로 예약해 줘",
    "제주도 항공권 보통 얼마나 해?",
    "스페인어로 고맙다는 말 어떻게 해?",
    "이 문장 자연스럽게 고쳐 줘: 저는 고양이를 두 마리 키웁니다.",
    "이 메일 요약해 줘.\n\n안녕하세요, 박선영입니다. 저는 해산물을 못 먹어서 다른 메뉴면 좋겠습니다.",
    "친구가 보낸 톡인데 뭐라고 답하지? '나 다음 달에 부산으로 이사 가'",
]


def heard(message):
    changes = asyncio.run(
        extract(
            message,
            [],
            create_bedrock_model(),
            source="chat:1",
            now=NOW,
            throttle_delays=BEDROCK_THROTTLE_DELAYS,
        )
    )
    return changes.remember + changes.sensitive


@pytest.mark.parametrize(("message", "fact", "about_user", "asked"), FACTS)
def test_only_the_fact_inside_a_request_is_remembered(message, fact, about_user, asked):
    memories = heard(message)
    found = [(fact in m.text, asked in m.text, m.about_user) for m in memories]
    assert found == [(True, False, about_user)], [m.text for m in memories]


@pytest.mark.parametrize(("message", "fact", "last_day"), TEMPORARY)
def test_temporary_fact_inside_a_request_ends_after_its_last_day(message, fact, last_day):
    memories = heard(message)
    ends = datetime.combine(last_day + timedelta(days=1), datetime.min.time(), SEOUL)
    found = [(fact in m.text, "찾아" in m.text, m.expires_at) for m in memories]
    assert found == [(True, False, ends)], [m.text for m in memories]


@pytest.mark.parametrize("message", REQUESTS)
def test_request_alone_is_not_remembered(message):
    assert [m.text for m in heard(message)] == []
