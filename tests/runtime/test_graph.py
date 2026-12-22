import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from app.contracts import Scope, Task, TaskStatus
from app.runtime import AgentRuntime


@pytest.fixture
def task():
    return Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal="오늘 오후 일정을 알려 줘",
        constraints=["조회만 허용"],
    )


def model_with(*replies):
    model = Mock(spec=BaseChatModel)
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(side_effect=replies)
    return model


def lookup(call_id, name="read_calendar"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


@tool
def read_calendar() -> str:
    """가상 일정을 읽는다."""
    return "14시 면접"


def test_direct_answer_preserves_task_and_constraints(task):
    model = model_with(AIMessage(content="언제 확인할까요?"))
    result = asyncio.run(AgentRuntime(model).run(task))
    assert result.task_id == task.task_id
    assert result.status == TaskStatus.COMPLETED
    assert result.message == "언제 확인할까요?"
    assert task.constraints[0] in model.ainvoke.call_args.args[0][-1].text


def test_each_observation_goes_back_to_model(task):
    model = model_with(lookup("a"), lookup("b"), AIMessage(content="오후 2시에 면접이 있습니다."))
    runtime = AgentRuntime(model, read_tools=[read_calendar], max_tool_calls=2)
    result = asyncio.run(runtime.run(task))
    assert result.status == TaskStatus.COMPLETED
    assert result.message == "오후 2시에 면접이 있습니다."
    history = model.ainvoke.call_args.args[0]
    assert [(m.tool_call_id, m.text) for m in history if isinstance(m, ToolMessage)] == [
        ("a", "14시 면접"),
        ("b", "14시 면접"),
    ]


def test_unknown_tool_stops_before_execution(task):
    model = model_with(lookup("a", "calendar_delete"))
    result = asyncio.run(AgentRuntime(model, read_tools=[read_calendar]).run(task))
    assert result.status == TaskStatus.FAILED
    assert "등록되지 않은" in result.message
    assert model.ainvoke.await_count == 1


def test_tool_failure_is_not_reported_as_success(task):
    @tool
    def unavailable() -> str:
        """실패를 재현한다."""
        raise RuntimeError("내부 오류")

    model = model_with(lookup("a", "unavailable"))
    result = asyncio.run(AgentRuntime(model, read_tools=[unavailable]).run(task))
    assert result.status == TaskStatus.FAILED
    assert "도구 실행에 실패" in result.message
    assert "내부 오류" not in result.message


@pytest.mark.parametrize("limits", [{"max_model_calls": 2, "max_tool_calls": 2}, {}])
def test_loop_stops_before_another_tool_call(task, limits):
    model = model_with(lookup("a"), lookup("b"))
    runtime = AgentRuntime(model, read_tools=[read_calendar], **limits)
    result = asyncio.run(runtime.run(task))
    assert result.status == TaskStatus.FAILED
    assert "호출 한도" in result.message
    assert model.ainvoke.await_count == 2
