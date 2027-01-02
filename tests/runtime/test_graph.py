import asyncio
from time import time
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.prebuilt import InjectedState
from pydantic import BaseModel, ConfigDict, field_validator

from app.contracts import AgentEvent, Task, TaskStatus, ToolOutcome
from app.contracts.interfaces import StepDriver, StepSpec, ToolSpec
from app.core.bedrock_limiter import BedrockLimiter, defer_retry
from app.core.config import BEDROCK_THROTTLE_DELAYS
from app.runtime import AgentRuntime, graph
from app.runtime.steps import ToolDispatcher
from app.runtime.trace import RunTrace

from .run_helpers import Bank, model_with, new_scope, read_pages, until


@pytest.fixture
def task():
    return Task(
        task_id=uuid4(),
        scope=new_scope(),
        source="user",
        goal="오늘 오후 일정을 알려 줘",
        constraints=["조회만 허용"],
    )


def lookup(call_id, name="read_calendar"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


@tool
def read_calendar() -> str:
    """가상 일정을 읽는다."""
    return "14시 면접"


def trace_lookup(task, model, *, reader=read_calendar, answer_stream=None, **limits):
    runtime = AgentRuntime(model, tools=[ToolSpec(tool=reader, needs_approval=False)], **limits)
    events = []
    result = asyncio.run(runtime.run(task, on_event=events.append, answer_stream=answer_stream))
    return result, events


def test_mixed_tools_share_a_turn_and_match_original_ids(task):
    driver = Mock(spec=StepDriver, model_calls=0)
    driver.plan_one.return_value = "next"
    driver.verify_one.return_value = False
    driver.finish.return_value = "30쪽까지 확인", ToolOutcome.PARTIAL
    factory = Mock(return_value=driver)
    stepper = StepSpec(create=factory, max_steps=30, timeout=10)
    request = AIMessage(
        content="",
        tool_calls=[
            {"name": "read_calendar", "args": {}, "id": "a"},
            {"name": "read_pages", "args": {"limit": 40}, "id": "b"},
            {"name": "read_calendar", "args": {}, "id": "c"},
        ],
    )
    model = model_with(request, AIMessage(content="완료"))
    runtime = AgentRuntime(
        model,
        tools=[
            ToolSpec(tool=read_calendar, needs_approval=False),
            ToolSpec(tool=read_pages, needs_approval=False, stepper=stepper),
        ],
        max_model_calls=2,
        max_tool_calls=3,
    )
    events = []
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert result.status == TaskStatus.COMPLETED
    factory.assert_called_once_with({"limit": 40}, 0, 0)
    assert driver.plan_one.await_count == driver.act_one.await_count == 30
    assert driver.verify_one.call_count == 30
    driver.finish.assert_awaited_once_with("step_limit")
    driver.close.assert_awaited_once()
    assert events[-1].tool_calls == 3 and events[-1].model_calls == 2
    assert [(e.call_index, e.tool_outcome) for e in events if e.event_type == "tool_completed"] == [
        (1, "unknown"),
        (2, "partial"),
        (3, "unknown"),
    ]
    assert "30쪽까지 확인" not in str(events)
    messages = model.ainvoke.call_args.args[0]
    assert [(m.tool_call_id, m.text) for m in messages if isinstance(m, ToolMessage)] == [
        ("a", "14시 면접"),
        ("b", "30쪽까지 확인"),
        ("c", "14시 면접"),
    ]


def test_stepper_requires_read_only_tool_and_valid_arguments(task):
    factory = Mock()
    stepper = StepSpec(create=factory, max_steps=1, timeout=1)
    with pytest.raises(ValueError, match="승인"):
        ToolSpec(tool=read_pages, needs_approval=True, stepper=stepper)
    model = model_with(lookup("bad", "read_pages"), AIMessage(content="쪽수를 알려 주세요."))
    runtime = AgentRuntime(
        model,
        tools=[ToolSpec(tool=read_pages, needs_approval=False, stepper=stepper)],
    )
    events = []
    assert asyncio.run(runtime.run(task, on_event=events.append)).status == TaskStatus.COMPLETED
    feedback = model.ainvoke.await_args.args[0][-1]
    assert feedback.tool_call_id == "bad" and "limit" in feedback.text
    assert events[-1].tool_calls == 0
    factory.assert_not_called()


@pytest.mark.parametrize("allow_reopen", [False, True])
def test_stop_during_planning_preserves_attempts_and_reopen_policy(task, allow_reopen):
    planning = asyncio.Event()

    async def wait_for_model():
        planning.set()
        await asyncio.Event().wait()

    first = Mock(spec=StepDriver, model_calls=1)
    first.plan_one.side_effect = wait_for_model
    second = Mock(spec=StepDriver, model_calls=1)
    second.plan_one.return_value = None
    second.finish.return_value = "종료"
    factory = Mock(side_effect=[first, second])
    policy = StepSpec(create=factory, max_steps=2, timeout=10, allow_reopen=allow_reopen)
    model = model_with(
        AIMessage(content="", tool_calls=[{"name": "read_pages", "args": {"limit": 2}, "id": "p"}]),
        AIMessage(content="완료"),
    )
    runtime = AgentRuntime(
        model,
        tools=[ToolSpec(tool=read_pages, needs_approval=False, stepper=policy)],
        checkpointer=InMemorySaver(),
    )

    async def scenario():
        events = []
        trace = RunTrace(task, events.append)
        worker = asyncio.create_task(runtime.run(task, trace=trace))
        await asyncio.wait_for(planning.wait(), 2)
        trace.suspended = True
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        first.close.assert_awaited_once()
        restored = RunTrace(task, events.append, run_id=trace.run_id, saved=trace.snapshot())
        result = await runtime.run(task, trace=restored)
        if allow_reopen:
            assert result.status == TaskStatus.COMPLETED
            factory.assert_called_with({"limit": 2}, 0, 1)
            second.act_one.assert_not_awaited()
        else:
            assert result.status == TaskStatus.FAILED
            factory.assert_called_once()
            assert events[-2].event_type == "tool_failed"
        assert events[-1].tool_calls == 1

    asyncio.run(scenario())


def test_default_budget_leaves_room_for_voice_after_20_sequential_tools(task):
    model = model_with(
        *(lookup(str(i)) for i in range(20)),
        AIMessage(content="READY"),
    )

    async def stream(messages, *, max_tokens):
        yield AIMessageChunk(content="done")

    model.astream = Mock(side_effect=stream)
    output = Mock(finish=AsyncMock())
    result, events = trace_lookup(task, model, answer_stream=output)
    assert result.status == TaskStatus.COMPLETED and result.message == "done"
    assert events[-1].tool_calls == 20
    assert events[-1].model_calls == 22
    history = model.ainvoke.await_args.args[0]
    assert [(m.tool_call_id, m.text) for m in history if isinstance(m, ToolMessage)] == [
        (str(i), "14시 면접") for i in range(20)
    ]
    output.finish.assert_awaited_once()


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("can_act", [False, True])
def test_only_a_run_without_approval_tools_is_told_it_cannot_act(task, can_act, voice):
    model = model_with(AIMessage(content="READY"))

    async def stream(messages, *, max_tokens):
        yield AIMessageChunk(content="done")

    model.astream = Mock(side_effect=stream)
    tools = [ToolSpec(tool=read_calendar, needs_approval=False)] + [Bank().spec()] * can_act
    runtime = AgentRuntime(model, tools=tools, checkpointer=InMemorySaver())
    output = Mock(finish=AsyncMock()) if voice else None
    asyncio.run(runtime.run(task, answer_stream=output))
    sent = [*model.ainvoke.await_args_list, *model.astream.call_args_list]
    told = ["변경이나 발송은 수행할 수 없습니다" in call.args[0][0].text for call in sent]
    assert told == [not can_act] * (1 + voice)


def test_default_tool_budget_is_cumulative_and_rejects_overflow_before_dispatch(task):
    def batch(start, end):
        return AIMessage(
            content="", tool_calls=[lookup(str(i)).tool_calls[0] for i in range(start, end)]
        )

    # 첫 10건 뒤의 11건은 일부도 실행하지 않는다. 정확히 20건인 경우는 위에서 확인한다.
    model = model_with(batch(0, 10), batch(10, 21), AIMessage(content="done"))
    result, events = trace_lookup(task, model)
    assert result.status == TaskStatus.FAILED and "호출 한도" in result.message
    assert events[-1].tool_calls == 10


def test_unknown_tool_stops_before_execution(task):
    model = model_with(lookup("a", "calendar_delete"))
    result, events = trace_lookup(task, model)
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
    result, events = trace_lookup(task, model, reader=unavailable)
    assert [e.event_type for e in events[-3:]] == ["tool_started", "tool_failed", "task_failed"]
    assert events[-2].tool_outcome == "unknown"
    assert events[-1].failure == result.message
    assert "내부 오류" not in str(events)
    assert result.status == TaskStatus.FAILED
    assert "도구 실행에 실패" in result.message
    assert "내부 오류" not in result.message


def test_model_call_limit_stops_before_another_tool_call(task):
    model = model_with(lookup("a"), lookup("b"))
    result, events = trace_lookup(task, model, max_model_calls=2)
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
    result, events = trace_lookup(task, model_with(first, last))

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
    _, events = trace_lookup(task, model_with(first, AIMessage(content="완료")))
    assert events[2].input_tokens == 10
    assert events[-1].input_tokens is events[-1].output_tokens is None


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


def test_concurrent_runtimes_isolate_models_tools_and_checkpoints(task):
    run_id = uuid4()
    both_reading = asyncio.Barrier(2)
    other = task.model_copy(update={"task_id": uuid4(), "scope": new_scope()})
    cases = [
        (task, "a", "14시 면접", "면접은 두 시입니다."),
        (other, "b", "16시 회의", "회의는 네 시입니다."),
    ]

    async def run_one(current, call_id, entry, answer):
        @tool("read_calendar")
        async def calendar() -> str:
            """현재 사용자의 가상 일정을 읽는다."""
            await both_reading.wait()
            return entry

        model = model_with(lookup(call_id), AIMessage(content=answer))
        saver = InMemorySaver()
        runtime = AgentRuntime(
            model, tools=[ToolSpec(tool=calendar, needs_approval=False)], checkpointer=saver
        )
        result = await runtime.run(current, run_id=run_id)
        assert result.status == TaskStatus.COMPLETED and result.message == answer
        return model, saver

    async def run_both():
        async with asyncio.timeout(5):
            return await asyncio.gather(*(run_one(*case) for case in cases))

    results = asyncio.run(run_both())
    for (_, call_id, entry, answer), (model, saver) in zip(cases, results, strict=True):
        checkpoint = saver.get({"configurable": {"thread_id": str(run_id)}})
        assert checkpoint is not None
        saved = checkpoint["channel_values"]["messages"]
        assert saved[-1].text == answer
        for messages in (model.ainvoke.await_args.args[0], saved):
            assert [(m.tool_call_id, m.text) for m in messages if isinstance(m, ToolMessage)] == [
                (call_id, entry)
            ]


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


def rejected(code="ThrottlingException", operation="Converse"):
    return ClientError({"Error": {"Code": code, "Message": "private-model"}}, operation)


def test_throttle_stops_after_one_attempt_without_waiting(task, caplog):
    model = model_with()
    model.ainvoke.side_effect = rejected()
    runtime = AgentRuntime(model, throttle_delays=BEDROCK_THROTTLE_DELAYS)
    events = []
    trace = RunTrace(task, events.append)
    result = asyncio.run(runtime.run(task, trace=trace))
    assert result.status == TaskStatus.FAILED
    assert events[-1].failure_code == events[-2].failure_code == "BEDROCK_THROTTLED"
    model.ainvoke.assert_awaited_once()
    assert trace.throttle_wait == 0
    assert [e.event_type for e in events] == [
        "task_started",
        "model_started",
        "model_failed",
        "task_failed",
    ]
    assert "private-model" not in caplog.text + str(events)


def test_wait_budget_is_shared_across_steps_but_not_runs(task, monkeypatch):
    wait = AsyncMock()
    monkeypatch.setattr(graph, "MAX_THROTTLE_WAIT", 3)
    model = model_with()

    async def queued(messages):
        # 매 단계 첫 송신 전에 2초씩 필요하다. 두 번째는 남은 1초로 시작할 수 없다.
        await defer_retry(2, fallback=wait)
        return lookup("once")

    model.ainvoke.side_effect = queued
    runtime = AgentRuntime(
        model, tools=[ToolSpec(tool=read_calendar, needs_approval=False)], throttle_delays=(2, 2)
    )
    for _ in range(2):
        events = []
        trace = RunTrace(task, events.append)
        result = asyncio.run(runtime.run(task, trace=trace))
        assert result.status == TaskStatus.FAILED
        assert events[-1].failure_code == "QUEUE_TIMEOUT"
        assert trace.throttle_wait == 2
        assert events[-1].tool_calls == 1
        assert events[-1].model_calls == 2
    assert wait.await_count == 2
    assert model.ainvoke.await_count == 4
    assert all(c.args == (2,) for c in wait.await_args_list)


def test_plain_timeout_is_not_retried_as_a_model_error(task):
    trace = RunTrace(task, None)
    model = model_with(TimeoutError())
    runtime = AgentRuntime(model, throttle_delays=BEDROCK_THROTTLE_DELAYS)
    result = asyncio.run(runtime.run(task, trace=trace))
    assert result.message == "모델 호출에 실패했습니다."
    model.ainvoke.assert_awaited_once()
    assert trace.throttle_wait == 0


def test_throttle_after_first_chunk_never_replays_speech(task):
    model = model_with()

    async def partial(messages, *, max_tokens):
        yield AIMessageChunk(content="첫 문장.")
        raise rejected(operation="ConverseStream")

    model.astream = Mock(side_effect=partial)
    output = Mock()
    runtime = AgentRuntime(model, throttle_delays=BEDROCK_THROTTLE_DELAYS)
    events = []
    trace = RunTrace(task, events.append)
    result = asyncio.run(runtime.run(task, answer_stream=output, trace=trace))
    assert result.status == TaskStatus.FAILED
    assert events[-1].failure_code == "BEDROCK_THROTTLED"
    output.feed.assert_called_once_with("첫 문장.")
    model.astream.assert_called_once()
    assert trace.throttle_wait == 0


def test_cancel_during_shared_cooldown_removes_unsent_request(task):
    events = []
    model = model_with()
    runtime = AgentRuntime(model, throttle_delays=BEDROCK_THROTTLE_DELAYS)

    async def scenario():
        limiter = BedrockLimiter()
        limiter._models["chat"].cooldown_until = asyncio.get_running_loop().time() + 10

        async def queued(messages):
            async with limiter.request("chat"):
                pytest.fail("대기 중 취소한 요청을 전송했습니다.")

        model.ainvoke.side_effect = queued
        running = asyncio.create_task(runtime.run(task, on_event=events.append))
        await until(lambda: limiter._pending)
        assert not limiter._pending[0].retry
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not limiter._pending and not limiter._active

    asyncio.run(scenario())
    model.ainvoke.assert_awaited_once()
    assert [e.event_type for e in events[-2:]] == ["model_cancelled", "task_cancelled"]


@pytest.mark.parametrize("late", ["model", "tool"])
def test_stop_request_blocks_next_call_after_late_result(task, late):
    events = []
    trace = RunTrace(task, events.append)
    model = model_with()
    calls = []

    async def reply(*args, **kwargs):
        calls.append("model")
        if len(calls) == 1:
            if late == "model":
                trace.stop_requested.set()
            return lookup("a")
        return AIMessage(content="완료")

    @tool
    async def read_calendar() -> str:
        """일정을 조회한다."""
        calls.append("tool")
        trace.stop_requested.set()
        return "조회 완료"

    model.ainvoke.side_effect = reply
    runtime = AgentRuntime(model, tools=[ToolSpec(tool=read_calendar, needs_approval=False)])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run(task, trace=trace))
    assert calls == (["model"] if late == "model" else ["model", "tool"])
    assert events[-1].event_type == "task_cancelled"


@pytest.mark.parametrize(
    "stage,reason",
    [("action", "deadline"), ("plan", "cancel"), ("action", "expired")],
)
def test_step_deadline_and_cancel_are_distinct(task, run_logs, stage, reason):
    async def scenario():
        entered = asyncio.Event()

        async def block():
            entered.set()
            await asyncio.Future()

        trace = RunTrace(task, None)
        driver = Mock(spec=StepDriver)
        driver.plan_one.side_effect = driver.act_one.side_effect = block
        driver.finish.return_value = ("중단", ToolOutcome.FAILED)
        policy = StepSpec(create=Mock(), max_steps=2, timeout=10)
        seconds = {"deadline": 0.05, "cancel": 10, "expired": -1}[reason]
        step = {"steps": int(stage == "action"), "deadline": time() + seconds}
        work = asyncio.create_task(
            ToolDispatcher.tick(driver, step, policy, trace, execute=stage == "action")
        )
        if reason == "cancel":
            await entered.wait()
            trace.stop_requested.set()
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
            driver.finish.assert_not_awaited()
        else:
            assert await work == ("중단", ToolOutcome.FAILED)
            driver.finish.assert_awaited_once_with("timeout")
        assert entered.is_set() == (reason != "expired")
        driver.verify_one.assert_not_called()

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    start, end = [event for event in run_logs() if event["stage"] == stage]
    assert start["status"] == "started" and start["call_id"] == end["call_id"]
    assert start["step"] == end["step"] == 1
    if reason == "cancel":
        assert end["status"] == "cancelled" and "error_code" not in end
    else:
        assert end["status"] == "failed" and end["error_code"] == "TIMEOUT"


@pytest.mark.parametrize("stage", ["plan", "act", "timeout"])
def test_stop_during_step_closes_driver_without_finishing(task, stage):
    events = []
    trace = RunTrace(task, events.append)
    driver = Mock(spec=StepDriver, model_calls=1)

    async def plan():
        if stage == "act":
            return "next"
        trace.stop_requested.set()
        if stage == "timeout":
            raise TimeoutError
        return "next"

    driver.plan_one.side_effect = plan
    driver.act_one.side_effect = trace.stop_requested.set
    driver.verify_one.return_value = True
    driver.finish.return_value = "done"
    policy = StepSpec(create=Mock(return_value=driver), max_steps=2, timeout=10)
    request = AIMessage(
        content="", tool_calls=[{"name": "read_pages", "args": {"limit": 2}, "id": "p"}]
    )
    runtime = AgentRuntime(
        model_with(request), tools=[ToolSpec(tool=read_pages, needs_approval=False, stepper=policy)]
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run(task, trace=trace))
    assert driver.act_one.await_count == (1 if stage == "act" else 0)
    driver.finish.assert_not_awaited()
    driver.close.assert_awaited_once()
    assert [e.event_type for e in events[-2:]] == ["tool_cancelled", "task_cancelled"]


@pytest.mark.parametrize("late_chunk", [True, False])
def test_stop_during_voice_stream_blocks_pending_speech(task, late_chunk):
    events = []
    trace = RunTrace(task, events.append)
    model = model_with()
    output = Mock(finish=AsyncMock())

    async def stream(messages, *, max_tokens):
        yield AIMessageChunk(content="first")
        trace.stop_requested.set()
        if late_chunk:
            yield AIMessageChunk(content="late")

    model.astream = Mock(side_effect=stream)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(AgentRuntime(model).run(task, trace=trace, answer_stream=output))
    output.feed.assert_called_once_with("first")
    output.finish.assert_not_awaited()
    assert events[-1].event_type == "task_cancelled"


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

        runtime = AgentRuntime(model, tools=[ToolSpec(tool=wait_for_cancel, needs_approval=False)])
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
    assert events[-2].tool_outcome == ("unknown" if stage == "tool" else None)


def test_unexpected_graph_error_closes_trace_and_propagates(task):
    runtime = AgentRuntime(model_with())
    runtime.graph = AsyncMock()
    runtime.graph.ainvoke.side_effect = RuntimeError("private-graph")
    events = []
    with pytest.raises(RuntimeError, match="private-graph"):
        asyncio.run(runtime.run(task, on_event=events.append))
    assert [e.event_type for e in events] == ["task_started", "task_failed"]
    assert "private-graph" not in str(events)


def test_strict_query_checks_public_input_before_state_injection(task):
    class Query(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid")
        number: int
        turn: Annotated[int, InjectedState("model_calls")]

        @field_validator("number")
        @classmethod
        def positive(cls, value):
            if value <= 0:
                raise ValueError("양수만 허용")
            return value

    received = []

    @tool(args_schema=Query)
    def search(number: int, turn: Annotated[int, InjectedState("model_calls")]) -> str:
        """현재 턴에 자료를 조회한다."""
        received.append((number, turn))
        return "확인"

    def request(call_id, **args):
        return AIMessage(content="", tool_calls=[{"name": "search", "id": call_id, "args": args}])

    model = model_with(
        request("typo", num=3),
        request("wrong", number="3"),
        request("zero", number=0),
        request("fixed", number=3),
        AIMessage(content="완료"),
    )
    runtime = AgentRuntime(model, tools=[ToolSpec(tool=search, needs_approval=False)])
    events = []
    result = asyncio.run(runtime.run(task, on_event=events.append))
    assert result.status == TaskStatus.COMPLETED and result.message == "완료"
    assert received == [(3, 4)]
    assert events[-1].tool_calls == 1
    for attempt in model.ainvoke.await_args_list[1:4]:
        feedback = attempt.args[0][-1]
        assert "number" in feedback.text and "turn" not in feedback.text
