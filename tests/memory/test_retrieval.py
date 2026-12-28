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
from app.memory.retrieval import OWN_MAX_CHARS, build_context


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
    old, new = now - timedelta(days=1), now + timedelta(days=1)
    expired = Memory(text="민수는 이번 주만 10시", source="chat:old", expires_at=old)
    mine = Memory(text="이번 주만 금주", source="chat:mine", expires_at=old, about_user=True)
    valid = Memory(text="민수는 다음 주까지 금주", source="chat:new", expires_at=new)
    model = ScriptedModel(ids=[1, 2, 3])

    context = asyncio.run(build_context(task, [expired, mine, valid], model))

    assert [memory["text"] for memory in model.seen] == [valid.text]
    assert context.memories == [valid]


def test_own_memories_are_passed_even_if_the_model_does_not_pick_them(task):
    """고르다 빠뜨려도 본인의 조건은 답변까지 간다. 다른 사람의 기억은 골라야 간다."""
    model = ScriptedModel(ids=[])
    context = asyncio.run(build_context(task, [MINSU, SPICY], model))
    assert context.memories == [SPICY]


def test_only_own_memories_need_no_model(task):
    model = ScriptedModel(ids=None)
    late = Memory(text="늦은 시간은 싫어", source="chat:late", about_user=True)
    assert asyncio.run(build_context(task, [SPICY, late], model)).memories == [SPICY, late]
    assert model.seen == []


@pytest.mark.parametrize(("extra", "kept"), [(0, 2), (1, 1)])
def test_own_memories_over_the_limit_are_selected_again(task, extra, kept):
    """한도를 넘으면 일부만 자르지 않고 모델이 모두 다시 고른다."""
    long = "가" * (OWN_MAX_CHARS - len(SPICY.text) + extra)
    records = [SPICY, Memory(text=long, source="chat:long", about_user=True), MINSU]
    model = ScriptedModel(ids=[1, 3])
    context = asyncio.run(build_context(task, records, model))
    assert [m["source"] for m in model.seen] == [m.source for m in records]
    assert context.memories == [*records[:kept], MINSU]


def test_model_is_told_which_memories_are_not_confirmed_as_the_users(task):
    model = ScriptedModel(ids=[])
    asyncio.run(build_context(task, [SPICY, MINSU], model))
    assert [memory["about_user"] for memory in model.seen] == [True, False]


def test_missing_selection_is_an_error_not_an_empty_context(task):
    with pytest.raises(RuntimeError):
        asyncio.run(build_context(task, [SPICY, MINSU], ScriptedModel(ids=None)))


def test_no_usable_memory_skips_the_model(task):
    model = ScriptedModel(ids=None)
    assert asyncio.run(build_context(task, [], model)).memories == []
    assert model.seen == []
