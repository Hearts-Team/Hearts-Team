"""docs/memory-requirements.md의 필수 장면. 기대 결과는 조진근이 구현 전에 정한 정답이다.

통과시키려고 기대 결과를 바꾸지 않는다. 바꿔야 하면 먼저 조진근에게 확인한다.
"""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import Memory, Scope, Task, TaskSource


@pytest.mark.xfail(
    raises=ImportError, strict=True, reason="app.memory.retrieval.build_context 구현 전"
)
def test_restaurant_scene_selects_evidence_and_keeps_whose_taste_it_is():
    """A. 맛집 예약. 누구와 가는지는 아직 모른다. 민수는 가상 인물이다."""
    from app.memory.retrieval import build_context

    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal="토요일 저녁에 둘이 갈 데 찾아 줘",
    )
    records = [
        Memory(text="지난주 택배 도착", source="delivery:last-week"),
        Memory(text="나는 매운 걸 못 먹어", source="chat:spicy"),
        Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu"),
        Memory(text="토요일 오후 2시 치과", source="calendar:saturday"),
        Memory(text="늦은 시간은 싫어", source="chat:late"),
    ]

    context = asyncio.run(build_context(task, records))

    assert context.scope == task.scope
    selected = {memory.source: memory for memory in context.memories}
    assert set(selected) == {"chat:spicy", "chat:late", "calendar:saturday", "chat:minsu"}
    # subject는 누구에 관한 기억인지 나타낸다. 민수의 취향이 사용자의 취향이 되면 실패다.
    assert selected["chat:spicy"].subject == "user"
    assert selected["chat:late"].subject == "user"
    assert selected["chat:minsu"].subject == "민수"
