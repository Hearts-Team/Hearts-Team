import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool

from app.contracts import AgentEvent, Scope, Task, TaskStatus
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
    runtime = AgentRuntime(model, read_tools=[read_calendar])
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
    events = []
    runtime = AgentRuntime(model, read_tools=[read_calendar])
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert events[-1].event_type == "task_failed"
    assert events[-1].tool_calls == 0
    assert "calendar_delete" not in str(events)
    assert result.status == TaskStatus.FAILED
    assert "등록되지 않은" in result.message
    assert model.ainvoke.await_count == 1


def test_tool_failure_is_not_reported_as_success(task):
    @tool
    def unavailable() -> str:
        """실패를 재현한다."""
        raise RuntimeError("내부 오류")

    model = model_with(lookup("a", "unavailable"))
    events = []
    runtime = AgentRuntime(model, read_tools=[unavailable])
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert [e.event_type for e in events[-3:]] == ["tool_started", "tool_failed", "task_failed"]
    assert events[-1].failure == result.message
    assert "내부 오류" not in str(events)
    assert result.status == TaskStatus.FAILED
    assert "도구 실행에 실패" in result.message
    assert "내부 오류" not in result.message


@pytest.mark.parametrize("limits", [{"max_model_calls": 2}, {"max_tool_calls": 1}])
def test_loop_stops_before_another_tool_call(task, limits):
    model = model_with(lookup("a"), lookup("b"))
    runtime = AgentRuntime(model, read_tools=[read_calendar], **limits)
    events = []
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert events[-1].tool_calls == 1
    assert events[-1].failure == result.message
    assert result.status == TaskStatus.FAILED
    assert "호출 한도" in result.message
    assert model.ainvoke.await_count == 2


def test_trace_records_actual_steps_and_usage_without_content(task):
    first = lookup("private-call-id")
    first.usage_metadata = {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    last = AIMessage(
        content="최종 응답",
        usage_metadata={"input_tokens": 25, "output_tokens": 7, "total_tokens": 32},
    )
    runtime = AgentRuntime(model_with(first, last), read_tools=[read_calendar])
    events = []
    result = asyncio.run(runtime.run(task, on_event=events.append))

    assert result.message == last.text
    assert [e.event_type for e in events] == [
        "task_started",
        "model_started",
        "model_completed",
        "tool_started",
        "tool_completed",
        "model_started",
        "model_completed",
        "task_completed",
    ]
    assert [e.sequence for e in events] == list(range(1, 9))
    assert [e.call_index for e in events] == [None, 1, 1, 1, 1, 2, 2, None]
    assert {e.task_id for e in events} == {task.task_id}
    assert len({e.run_id for e in events}) == 1
    for event in events:
        assert event.occurred_at.utcoffset().total_seconds() == 0
        if event.event_type.endswith("_started"):
            assert event.duration_ms is None
        else:
            assert 0 <= event.duration_ms <= events[-1].duration_ms
        assert AgentEvent.model_validate_json(event.model_dump_json()) == event
    assert events[2].input_tokens == 10
    assert events[4].tool_name == "read_calendar"
    end = events[-1]
    assert (end.model_calls, end.tool_calls, end.input_tokens, end.output_tokens) == (2, 1, 35, 11)
    data = "".join(e.model_dump_json() for e in events)
    for private in (
        task.goal,
        *task.constraints,
        str(task.scope.user_id),
        "private-call-id",
        "14시 면접",
        last.text,
    ):
        assert private not in data


def test_missing_usage_is_not_counted_as_zero(task):
    first = lookup("a")
    first.usage_metadata = {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}
    runtime = AgentRuntime(model_with(first, AIMessage(content="완료")), read_tools=[read_calendar])
    events = []
    asyncio.run(runtime.run(task, on_event=events.append))
    assert events[2].input_tokens == 10
    assert events[-1].input_tokens is events[-1].output_tokens is None


def test_parallel_tool_calls_are_paired_in_completion_order(task):
    events = []
    release = asyncio.Event()

    @tool
    async def fetch(key: str) -> str:
        """첫 번째 요청은 두 번째 요청의 종료 이벤트가 올 때까지 기다린다."""
        if key == "private-first":
            await asyncio.wait_for(release.wait(), timeout=2)
        return key

    def observe(event):
        events.append(event)
        if event.event_type == "tool_completed" and event.call_index == 2:
            release.set()

    calls = [
        {"name": "fetch", "args": {"key": key}, "id": key}
        for key in ("private-first", "private-second")
    ]
    model = model_with(AIMessage(content="", tool_calls=calls), AIMessage(content="완료"))
    runtime = AgentRuntime(model, read_tools=[fetch])
    result = asyncio.run(runtime.run(task, on_event=observe))
    assert result.status == TaskStatus.COMPLETED
    assert [(e.event_type, e.call_index) for e in events if e.tool_name] == [
        ("tool_started", 1),
        ("tool_started", 2),
        ("tool_completed", 2),
        ("tool_completed", 1),
    ]
    assert events[-1].tool_calls == 2
    assert "private-" not in str(events)


def test_concurrent_runs_of_same_task_have_isolated_traces(task):
    model = model_with(AIMessage(content="하나"), AIMessage(content="둘"))
    runtime = AgentRuntime(model)
    first, second = [], []

    async def run_both():
        await asyncio.gather(
            runtime.run(task, on_event=first.append), runtime.run(task, on_event=second.append)
        )

    asyncio.run(run_both())
    assert first[0].run_id != second[0].run_id
    for events in (first, second):
        assert {e.run_id for e in events} == {events[0].run_id}
        assert [e.sequence for e in events] == [1, 2, 3, 4]
        assert events[-1].model_calls == 1


def test_failed_model_and_observer_keep_exception_text_private(task, caplog):
    events = []
    runtime = AgentRuntime(model_with(RuntimeError("private-model"), AIMessage(content="완료")))
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert result.status == TaskStatus.FAILED
    assert [e.event_type for e in events[-2:]] == ["model_failed", "task_failed"]
    assert "private-model" not in str(events)

    observer = Mock(side_effect=RuntimeError("private-observer"))
    result = asyncio.run(runtime.run(task, on_event=observer))
    assert result.status == TaskStatus.COMPLETED
    observer.assert_called_once()
    assert "private-" not in caplog.text


@pytest.mark.parametrize("stage", ["model", "tool"])
def test_cancellation_is_traced_and_propagated(task, stage):
    events = []

    async def cancel_during_call():
        entered = asyncio.Event()

        async def block(*args):
            entered.set()
            await asyncio.Future()

        @tool
        async def wait_for_cancel() -> str:
            """실행이 취소될 때까지 대기한다."""
            return await block()

        model = model_with(lookup("a", "wait_for_cancel"))
        if stage == "model":
            model.ainvoke.side_effect = block

        runtime = AgentRuntime(model, read_tools=[wait_for_cancel])
        running = asyncio.create_task(runtime.run(task, on_event=events.append))
        await asyncio.wait_for(entered.wait(), timeout=2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    asyncio.run(cancel_during_call())
    assert [e.event_type for e in events[-3:]] == [
        f"{stage}_started",
        f"{stage}_cancelled",
        "task_cancelled",
    ]


def test_unexpected_graph_error_closes_trace_and_propagates(task):
    runtime = AgentRuntime(model_with())
    runtime.graph = AsyncMock()
    runtime.graph.ainvoke.side_effect = RuntimeError("private-graph")
    events = []
    with pytest.raises(RuntimeError, match="private-graph"):
        asyncio.run(runtime.run(task, on_event=events.append))
    assert [e.event_type for e in events] == ["task_started", "task_failed"]
    assert "private-graph" not in str(events)
