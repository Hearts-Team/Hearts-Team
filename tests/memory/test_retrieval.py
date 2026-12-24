"""모델의 판단과 무관하게 항상 지켜야 하는 규칙. 실제 모델을 호출하지 않는다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.contracts import Memory, Scope, Task, TaskSource
from app.memory.retrieval import build_context


class ScriptedModel(BaseChatModel):
    """정해 둔 번호를 고르고, 받은 기억을 남긴다. ids가 None이면 고르지 않고 말로만 답한다."""

    ids: list[int] | None
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.extend(json.loads(messages[-1].content)["memories"])
        calls = []
        if self.ids is not None:
            calls = [{"name": "Selection", "args": {"ids": self.ids}, "id": "call-1"}]
        message = AIMessage(content="", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=message)])

    @property
    def _llm_type(self):
        return "scripted"


@pytest.fixture
def task():
    return Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source=TaskSource.USER,
        goal="저녁 먹을 곳 찾아 줘",
    )


SPICY = Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True)
MINSU = Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu")


def test_selected_memories_are_returned_unchanged(task):
    """모델은 번호만 고른다. 없는 번호와 중복은 결과에 영향을 주지 않는다."""
    parcel = Memory(text="지난주 택배 도착", source="delivery:last-week")
    model = ScriptedModel(ids=[3, 1, 3, 99])

    context = asyncio.run(build_context(task, [SPICY, parcel, MINSU], model))

    assert context.scope == task.scope
    assert context.memories == [SPICY, MINSU]


def test_expired_memory_never_reaches_model_or_context(task):
    now = datetime.now(UTC)
    expired = Memory(text="이번 주만 10시", source="chat:old", expires_at=now - timedelta(days=1))
    valid = Memory(text="다음 주까지 금주", source="chat:new", expires_at=now + timedelta(days=1))
    model = ScriptedModel(ids=[1, 2])

    context = asyncio.run(build_context(task, [expired, valid], model))

    assert [memory["text"] for memory in model.seen] == [valid.text]
    assert context.memories == [valid]


def test_model_is_told_which_memories_are_not_confirmed_as_the_users(task):
    model = ScriptedModel(ids=[])
    asyncio.run(build_context(task, [SPICY, MINSU], model))
    assert [memory["about_user"] for memory in model.seen] == [True, False]


def test_missing_selection_is_an_error_not_an_empty_context(task):
    with pytest.raises(RuntimeError):
        asyncio.run(build_context(task, [SPICY], ScriptedModel(ids=None)))


def test_no_usable_memory_skips_the_model(task):
    model = ScriptedModel(ids=None)
    assert asyncio.run(build_context(task, [], model)).memories == []
    assert model.seen == []
