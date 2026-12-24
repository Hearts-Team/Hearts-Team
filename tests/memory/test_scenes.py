"""docs/memory-requirements.md의 필수 장면을 실제 모델로 확인한다. 추론 요금이 발생한다.

맛집 장면의 기대 결과는 조진근이 구현 전에 정한 정답이다.
통과시키려고 기대 결과를 바꾸지 않는다. 바꿔야 하면 먼저 조진근에게 확인한다.

HEARTS_BEDROCK_TESTS=1 uv run --locked --env-file .env pytest -q tests/memory/test_scenes.py
"""

import asyncio
import os
from uuid import uuid4

import pytest

from app.contracts import Memory, Scope, Task, TaskSource
from app.core.llm import create_bedrock_model
from app.memory.retrieval import build_context

pytestmark = pytest.mark.skipif(
    not os.environ.get("HEARTS_BEDROCK_TESTS"), reason="needs Bedrock (paid)"
)


def select(goal, records):
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal=goal,
    )
    context = asyncio.run(build_context(task, records, create_bedrock_model()))
    return {memory.source: memory for memory in context.memories}


def test_restaurant_scene_uses_only_the_users_own_memories():
    """A. 맛집 예약. 누구와 가는지는 아직 모른다. 민수는 가상 인물이다."""
    selected = select(
        "토요일 저녁에 둘이 갈 데 찾아 줘",
        [
            Memory(text="지난주 택배 도착", source="delivery:last-week"),
            Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True),
            Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu"),
            Memory(text="토요일 오후 2시 치과", source="calendar:saturday", about_user=True),
            Memory(text="늦은 시간은 싫어", source="chat:late", about_user=True),
        ],
    )

    # 민수와 간다는 말이 없으므로 민수의 기억은 꺼내지 않는다.
    assert set(selected) == {"chat:spicy", "chat:late", "calendar:saturday"}


def test_friend_named_in_the_request_brings_that_friends_memory_only():
    selected = select(
        "토요일 저녁에 민수랑 갈 데 찾아 줘",
        [
            Memory(text="친구 하은은 새우를 못 먹어", source="chat:haeun"),
            Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True),
            Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu"),
            Memory(text="지난주 택배 도착", source="delivery:last-week"),
        ],
    )

    assert set(selected) == {"chat:spicy", "chat:minsu"}
    # 민수의 취향이 사용자의 취향이 되면 실패다.
    assert not selected["chat:minsu"].about_user


def test_restaurant_variant_with_other_people_food_and_day():
    """맛집 장면의 문구에 맞춘 구현이 아닌지 확인한다."""
    selected = select(
        "일요일 점심에 친구랑 먹을 곳 골라 줘",
        [
            Memory(text="난 오이 들어간 건 안 먹어", source="chat:cucumber", about_user=True),
            Memory(text="노트북 충전기 배송 완료", source="delivery:charger"),
            Memory(text="지영이는 땅콩 알레르기가 있어", source="chat:jiyoung"),
            Memory(text="일요일 오후 3시 기차", source="calendar:sunday", about_user=True),
            Memory(text="전기 요금 납부 완료", source="mail:electricity"),
        ],
    )

    assert set(selected) == {"chat:cucumber", "calendar:sunday"}


def test_unrelated_memories_are_not_brought_up():
    selected = select(
        "1마일이 몇 킬로미터야?",
        [
            Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True),
            Memory(text="지난주 택배 도착", source="delivery:last-week"),
        ],
    )

    assert selected == {}
