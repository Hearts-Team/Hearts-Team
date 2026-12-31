"""새 조회 그래프와 기존 Gateway를 가상 업무로 대조한다."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.contracts import Task, TaskStatus, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.core import gateway
from app.runtime import AgentRuntime
from app.runtime.demo import DemoModel, schedule_tool
from app.runtime.read_decision import Basis, ReadSnapshot, decide
from app.runtime.read_loop import ReadGoal, run_read_loop

from .run_helpers import model_with, new_scope


@pytest.fixture
def task():
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal="월요일 일정 알려줘")


def schedule(task, lookups, *days):
    spec = ToolSpec(tool=schedule_tool(lambda day, text: lookups.append(day)), needs_approval=False)

    def goal(day):
        return ReadGoal(
            task=task,
            label=day,
            tool=spec.tool.name,
            arguments={"day": day},
            answer=lambda text: f"{day} {text}" if text.strip() else None,
        )

    return {"tools": [spec], "goals": [goal(d) for d in days or ("월요일",)]}


def call(call_id, day="월요일"):
    return {"name": "get_schedule", "args": {"day": day}, "id": call_id}


def reply(*calls):
    return AIMessage(content="", tool_calls=list(calls))


def test_opt_in_keeps_gateway_and_stops_at_verified_goal(task, monkeypatch):
    invocations = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invocations)
    events, lookups = [], []
    params = schedule(task, lookups)
    result = asyncio.run(run_read_loop(task, DemoModel(), **params, on_event=events.append))
    assert result.status == TaskStatus.COMPLETED
    assert result.message == "월요일 오후 2시 면접"
    assert events[-1].event_type == "task_completed" and events[-1].failure is None
    assert lookups == ["월요일"]
    assert events[-1].model_calls == events[-1].tool_calls == invocations.await_count == 1
    assert isinstance(invocations.await_args.kwargs["tools"], gateway.ToolBindings)
    assert "오후 2시 면접" not in str(events)

    # 기존 그래프는 같은 가상 조회를 마치고 답변 모델을 호출한다.
    invocations.reset_mock()
    existing = AgentRuntime(DemoModel(), tools=params["tools"])
    old = asyncio.run(existing.run(task))
    assert old.status == TaskStatus.COMPLETED and result.message in old.message
    assert invocations.await_count == 2


def test_last_model_turn_can_still_read_but_cannot_start_another_model(task):
    lookups = []
    model = model_with(reply(call("a")))
    result = asyncio.run(run_read_loop(task, model, **schedule(task, lookups), max_model_calls=1))
    assert result.status == TaskStatus.COMPLETED
    assert lookups == ["월요일"] and model.ainvoke.await_count == 1


def test_mixed_repeated_and_independent_reads_fit_graph_limit(task):
    seen = []

    @tool(response_format="content_and_artifact")
    def page(number: int) -> tuple[str, ToolOutcome]:
        """한 페이지를 읽는다."""
        seen.append(number)
        return str(number), ToolOutcome.SUCCEEDED

    def request(n):
        return {"name": page.name, "args": {"number": n}, "id": f"p{n}"}

    task.goal = "0에서 18까지 페이지를 읽어 줘"
    pages = range(19)
    model = model_with(reply({**request(0), "id": "original"}), reply(*(request(i) for i in pages)))
    result = asyncio.run(
        run_read_loop(
            task,
            model,
            tools=[ToolSpec(tool=page, needs_approval=False)],
            goals=[ReadGoal(task, "쪽", page.name, {"number": i}, str) for i in pages],
            max_model_calls=3,
            max_tool_calls=20,
        )
    )
    assert result.status == TaskStatus.COMPLETED and seen == list(pages)
    assert model.ainvoke.await_count == 2


@pytest.mark.parametrize(
    "proposal",
    [
        reply(call("a"), call("a", "화요일")),
        reply(call("a"), call(" ", "화요일")),
        reply(call("a"), call("b", "일요일")),
        reply(call("a"), call("b")),
        reply(call("a"), {"name": "write", "args": {}, "id": "b"}),
        AIMessage(content="이미 조회했습니다."),
    ],
)
def test_rejects_whole_invalid_batch_and_unsupported_claim(task, proposal):
    lookups = []
    model = model_with(proposal)
    result = asyncio.run(run_read_loop(task, model, **schedule(task, lookups, "월요일", "화요일")))
    assert result.status == TaskStatus.FAILED
    assert lookups == [] and model.ainvoke.await_count == 1
    assert "이미 조회했습니다." not in result.message


@pytest.mark.parametrize("independent", [False, True])
def test_first_repeat_is_not_executed_but_new_scope_survives(task, independent):
    task.goal = "월요일과 화요일 일정을 확인해 줘"
    lookups, events = [], []
    again = [call("new-id")]
    if independent:
        again.append(call("next", "화요일"))
    model = model_with(reply(call("first")), reply(*again))
    result = asyncio.run(
        run_read_loop(
            task, model, **schedule(task, lookups, "월요일", "화요일"), on_event=events.append
        )
    )
    assert lookups == (["월요일", "화요일"] if independent else ["월요일"])
    assert model.ainvoke.await_count == events[-1].model_calls == 2
    assert "오후 2시 면접" not in str(model.ainvoke.await_args.args[0])
    assert events[-1].tool_calls == len(lookups)
    assert "월요일 오후 2시 면접" in result.message
    if independent:
        assert result.status == TaskStatus.COMPLETED
        assert "화요일 오전 10시 팀 회의" in result.message
    else:
        assert result.status == TaskStatus.PARTIAL_FAILED
        assert "화요일" in result.message and "팀 회의" not in result.message
        assert "반복" in result.message


def test_partial_keeps_limit_reason_for_unstarted_read(task):
    task.goal = "월요일과 화요일 일정을 확인해 줘"
    lookups, events = [], []
    model = model_with(reply(call("one")))
    result = asyncio.run(
        run_read_loop(
            task,
            model,
            **schedule(task, lookups, "월요일", "화요일"),
            max_tool_calls=1,
            on_event=events.append,
        )
    )
    assert result.status == TaskStatus.PARTIAL_FAILED
    assert "월요일 오후 2시 면접" in result.message and "화요일 · 조회 한도" in result.message
    assert sum(e.event_type == "task_completed" for e in events) == 1
    assert events[-1].failure is None and events[-1].tool_calls == 1
    assert model.ainvoke.await_count == 1 and lookups == ["월요일"]


def test_expired_second_read_stops_after_partial_success(task, monkeypatch):
    from app.runtime.read_loop import _ReadAgent

    task.goal = "월요일과 화요일 일정"
    lookups, events = [], []
    model = model_with(reply(call("one")), reply(call("two", "화요일")))
    monkeypatch.setattr(_ReadAgent, "_still_allowed", lambda agent, original: not agent.verified)
    result = asyncio.run(
        run_read_loop(
            task, model, **schedule(task, lookups, "월요일", "화요일"), on_event=events.append
        )
    )
    assert lookups == ["월요일"]
    assert result.status == TaskStatus.PARTIAL_FAILED
    assert "월요일 오후 2시 면접" in result.message and "바뀌어" in result.message
    assert events[-1].tool_calls == 1


def test_unreadable_result_does_not_discard_other_verified_facts(task):
    def broken(value):
        raise RuntimeError("private-error")

    task.goal = "월요일과 화요일 일정을 확인해 줘"
    model = model_with(reply(call("m"), call("t", "화요일")))
    params = schedule(task, [], "월요일", "화요일")
    params["goals"][1] = replace(params["goals"][1], answer=broken)
    result = asyncio.run(run_read_loop(task, model, **params))
    assert result.status == TaskStatus.PARTIAL_FAILED
    assert (
        "월요일 오후 2시 면접" in result.message and "화요일 · 조회 결과를 검증" in result.message
    )
    assert "private-error" not in result.message and "팀 회의" not in result.message
    assert model.ainvoke.await_count == 1


def test_existing_call_id_cannot_be_reassigned_to_another_target(task):
    task.goal = "월요일과 화요일 일정을 확인해 줘"
    model = model_with(reply(call("a")), reply(call("a", "화요일")))
    lookups = []
    result = asyncio.run(run_read_loop(task, model, **schedule(task, lookups, "월요일", "화요일")))
    assert result.status == TaskStatus.PARTIAL_FAILED
    assert lookups == ["월요일"] and model.ainvoke.await_count == 2


def test_rejects_different_owner_and_writes_before_model(task):
    model = model_with()
    params = schedule(task, [])
    wrong = task.model_copy(update={"scope": new_scope()})
    with pytest.raises(ValueError, match="원 업무"):
        asyncio.run(run_read_loop(wrong, model, **params))
    params["tools"] = [ToolSpec(tool=params["tools"][0].tool, needs_approval=True)]
    with pytest.raises(ValueError, match="읽기 도구"):
        asyncio.run(run_read_loop(task, model, **params))
    model.ainvoke.assert_not_awaited()


def test_model_failure_does_not_restart_decision_or_expose_input(task):
    model = model_with(RuntimeError("private-provider-body"), reply(call("retry")))
    lookups, events = [], []
    result = asyncio.run(
        run_read_loop(task, model, **schedule(task, lookups), on_event=events.append)
    )
    assert result.status == TaskStatus.FAILED and not lookups
    assert model.ainvoke.await_count == events[-1].model_calls == 1
    assert "private-provider-body" not in result.message + str(events)
    assert "월요일" in result.message and "월요일" not in str(events)
    assert events[-1].event_type == "task_failed"


def test_model_stop_after_verified_result_is_partial_and_not_retried(task):
    task.goal = "월요일과 화요일 일정을 확인해 줘"
    model = model_with(reply(call("m")), RuntimeError("private-failure"))
    lookups, events = [], []
    result = asyncio.run(
        run_read_loop(
            task, model, **schedule(task, lookups, "월요일", "화요일"), on_event=events.append
        )
    )
    assert lookups == ["월요일"] and model.ainvoke.await_count == 2
    assert result.status == TaskStatus.PARTIAL_FAILED
    assert "월요일 오후 2시 면접" in result.message and "화요일" in result.message
    assert "private-failure" not in result.message + str(events)
    assert events[-1].event_type == "task_completed" and events[-1].failure is None
    assert "월요일" not in str(events)


def test_cancellation_is_local_to_one_run(task):
    async def scenario():
        entered = asyncio.Event()

        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        model = model_with()
        model.ainvoke.side_effect = pending
        lookups, events = [], []
        blocked = asyncio.create_task(
            run_read_loop(task, model, **schedule(task, lookups), on_event=events.append)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            other = task.model_copy(update={"scope": new_scope(), "task_id": uuid4()})
            result = await run_read_loop(other, DemoModel(), **schedule(other, []))
            assert result.status == TaskStatus.COMPLETED
        finally:
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
        assert not lookups and events[-1].event_type == "task_cancelled"
        assert model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_read_decision_uses_only_verified_refs_and_preserves_basis():
    basis = Basis("run", 3, 2, "job", 1)
    snapshot = ReadSnapshot(basis, ("a", "b"), ("a",), ("b",), (), False)
    proposal = decide(snapshot)
    assert proposal.basis == basis and proposal.reason == "partial"
    assert proposal == decide(snapshot)
    complete = ReadSnapshot(basis, ("a",), ("a",), (), (), False)
    assert decide(complete).reason == "verified"
    skipped = ReadSnapshot(basis, ("a", "b"), ("a",), (), (), True, excluded=("b",))
    assert decide(skipped).kind == "finish" and decide(skipped).reason == "verified"
    with pytest.raises(ValueError):
        decide(ReadSnapshot(basis, ("a",), ("a",), (), (), True, excluded=("a",)))
    with pytest.raises(ValueError):
        decide(ReadSnapshot(basis, ("a",), ("b",), (), (), False))
