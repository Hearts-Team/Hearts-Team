"""Memory가 고른 기억이 답변을 만드는 모델까지 전달되는지 확인한다. 실제 모델은 호출하지 않는다."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk

from app.contracts import Context, Memory, Task
from app.runtime import AgentRuntime

from .run_helpers import new_scope

SPICY = Memory(text="나는 매운 걸 못 먹어", source="chat:spicy", about_user=True)
MINSU = Memory(text="친구 민수는 회를 못 먹어", source="chat:minsu")


@pytest.fixture
def task():
    return Task(
        task_id=uuid4(),
        scope=new_scope(),
        source="user",
        goal="저녁 먹을 곳 찾아 줘",
        constraints=["조회만 허용"],
    )


@pytest.fixture
def model():
    model = Mock(spec=BaseChatModel)
    model.ainvoke = AsyncMock(return_value=AIMessage(content="완료"))
    return model


def memories_in(message):
    return json.loads(message.text.splitlines()[-1])


def test_memories_reach_the_model_with_whose_they_are(task, model):
    preference = SPICY.model_copy(update={"text": '점심: "순한 맛", 저녁은  따로\n정할게'})
    context = Context(scope=task.scope, memories=[preference, MINSU])
    asyncio.run(AgentRuntime(model).run(task, context=context))

    request = model.ainvoke.call_args.args[0][-1]
    assert request.text.startswith(task.goal)
    assert memories_in(request) == [
        {"text": preference.text, "source": preference.source, "about_user": True},
        {"text": MINSU.text, "source": MINSU.source, "about_user": False},
    ]


def test_voice_answer_also_gets_memories(task, model):
    async def stream(messages, *, max_tokens):
        yield AIMessageChunk(content="완료")

    model.astream = Mock(side_effect=stream)
    context = Context(scope=task.scope, memories=[SPICY])
    output = Mock(finish=AsyncMock())
    asyncio.run(AgentRuntime(model).run(task, context=context, answer_stream=output))

    assert memories_in(model.astream.call_args.args[0][-1])[0]["text"] == SPICY.text


def test_empty_context_sends_the_same_request_as_no_context(task, model):
    runtime = AgentRuntime(model)
    result = asyncio.run(runtime.run(task))
    assert result.task_id == task.task_id
    assert result.status == "completed" and result.message == "완료"
    asyncio.run(runtime.run(task, context=Context(scope=task.scope)))

    without, empty = (call.args[0] for call in model.ainvoke.call_args_list)
    assert task.constraints[0] in without[-1].text
    assert [m.text for m in without] == [m.text for m in empty]


def test_another_users_memory_is_rejected_before_calling_the_model(task, model):
    other = Context(scope=new_scope(), memories=[SPICY])
    with pytest.raises(ValueError):
        asyncio.run(AgentRuntime(model).run(task, context=other))
    model.ainvoke.assert_not_called()
