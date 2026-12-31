"""기존 그래프에서 한 실행의 조회 근거만 7c 판단에 쓰는지 확인한다."""

import asyncio
from uuid import uuid4

import pytest
from langchain_core.tools import tool

from app.contracts import Task, ToolOutcome
from app.runtime import AgentRuntime, checkpoint
from app.runtime.trace import RunTrace

from .run_helpers import call, new_scope, script
from .test_task_progress import lookup, old_index, plan, reader, send, step, submit_spec


def run(model, *tools, enabled=True, **limits):
    task = Task(task_id=uuid4(), scope=new_scope(), source="user", goal="가상 업무")
    trace = RunTrace(task, None)
    agent = AgentRuntime(
        model,
        tools=tools,
        decision_7c=enabled,
        checkpointer=checkpoint.memory_storage().saver,
        **limits,
    )
    return asyncio.run(agent.run(task, trace=trace)), trace


@pytest.mark.parametrize("enabled", [False, True])
def test_only_trial_skips_identical_read_and_accepts_new_arguments(enabled, run_logs):
    seen = []

    @tool(response_format="content_and_artifact")
    def page(number: int):
        """가상 페이지를 조회한다."""
        seen.append(number)
        return "가상 조회", ToolOutcome.SUCCEEDED

    model = script(
        [call("page", "first", number=1)],
        [call("page", "again", number=1)],
        [call("page", "again2", number=1)],
        [call("page", "new", number=2)],
        "두 곳을 확인했습니다.",
    )
    result, trace = run(model, reader(page), enabled=enabled)
    assert result.status == "completed" and trace.model_calls == 5
    assert seen == ([1, 2] if enabled else [1, 1, 1, 2])
    assert trace.tool_calls == len(seen)
    decisions = [r for r in run_logs() if r["stage"] == "decision_7c"]
    assert [r["status"] for r in decisions] == (
        ["completed", "stopped", "stopped", "completed"] if enabled else []
    )
    assert "가상" not in str(decisions)


def test_failed_step_can_change_reader_without_rereading_success():
    first = step("첫 자료", "lookup")
    model = script(
        plan(first, step("다음 자료", "old_index", 1)),
        [call("old_index", "early")],
        [call("lookup", "one")],
        [call("old_index", "two")],
        "다 했습니다.",
        plan(first, step("다음 자료", "other", 1), ident="amend"),
        [call("other", "three")],
        "서로 다른 자료를 확인했습니다.",
    )

    @tool(response_format="content_and_artifact")
    def other():
        """다른 창구를 조회한다."""
        return "두 번째 자료", ToolOutcome.SUCCEEDED

    result, trace = run(model, reader(lookup), reader(old_index), reader(other))
    assert result.status == "completed" and trace.tool_calls == 3
    history = [c.args[0] for c in model.ainvoke.await_args_list]
    assert "선행" in history[2][-1].text
    assert "가능한 조회 단계는 2" in history[3][0].text
    assert "조회 단계 2의 근거가 부족" in history[5][0].text
    assert "다 했습니다" not in str(history[5])
    assert "1 succeeded" in history[6][0].text
    assert "조회 단계를 모두 확인" in history[7][0].text


def test_unknown_read_does_not_authorize_a_dependent_write():
    @tool(response_format="content_and_artifact")
    def unresolved():
        """가상 신청 상태를 조회한다."""
        return "완료라고 적힌 화면", ToolOutcome.UNKNOWN

    sent = []
    model = script(
        plan(step("조회", "unresolved"), step("신청", "submit", 1)),
        [call("unresolved", "first")],
        [call("unresolved", "repeat")],
        send("north"),
        "신청했습니다.",
    )
    result, trace = run(model, reader(unresolved), submit_spec(sent))
    assert not sent and trace.tool_calls == 1
    assert result.status == "partial_failed"
    assert "결과 미확인" in result.message and "미실행" in result.message
    assert "미확인" in model.ainvoke.await_args_list[3].args[0][-1].text


@pytest.mark.parametrize(("limit", "expected"), [(3, 3), (8, 4)])
def test_replan_respects_budget_and_does_not_accept_unsupported_completion(limit, expected):
    model = script(
        plan(step("실패한 조회", "old_index")),
        [call("old_index", "failed")],
        "성공했어요.",
        "다시 성공했어요.",
    )
    result, trace = run(model, reader(old_index), max_model_calls=limit)
    assert "가능한 조회 단계는 1" in model.ainvoke.await_args_list[1].args[0][0].text
    assert trace.model_calls == expected and trace.tool_calls == 1
    assert result.status == "partial_failed" and "실패" in result.message


@pytest.mark.parametrize("replace_unknown", [False, True])
def test_confirmed_change_allows_same_read_again_on_the_original_run(replace_unknown):
    from app.contracts import ApprovalStatus

    @tool(response_format="content_and_artifact")
    def source():
        """원래 자료의 상태를 확인한다."""
        return "미확인", ToolOutcome.UNKNOWN

    sent = []
    later = (step("신청", "submit", 1), step("재확인", "lookup", 2))
    initial = (
        [
            plan(step("확인", "source"), *later),
            [call("source", "first")],
            [call("source", "repeat")],
        ]
        if replace_unknown
        else []
    )
    model = script(
        *initial,
        plan(step("확인", "lookup"), *later, ident="current"),
        [call("lookup", "before")],
        send("north"),
        [call("lookup", "after")],
        "확인했습니다.",
    )
    task = Task(task_id=uuid4(), scope=new_scope(), source="user", goal="신청하고 확인해 줘")
    trace = RunTrace(task, None)
    saver = checkpoint.memory_storage().saver

    def agent():
        return AgentRuntime(
            model,
            tools=[reader(source), reader(lookup), submit_spec(sent, "succeeded")],
            decision_7c=True,
            checkpointer=saver,
        )

    async def scenario():
        waiting = await agent().run(task, trace=trace, finish_trace=False)
        reads = 2 if replace_unknown else 1
        assert waiting.status == "waiting_approval" and trace.tool_calls == reads and not sent
        restored = agent()
        approval = await restored.pending_approval(trace.run_id)
        decision = approval.model_copy(update={"status": ApprovalStatus.APPROVED})
        final = await restored.run(task, trace=trace, decision=decision)
        assert final.status == "completed" and trace.tool_calls == reads + 2
        assert [a.operation_id for a in sent] == [approval.action.operation_id]

    asyncio.run(scenario())


@pytest.mark.parametrize("resolved", [False, True])
def test_unplanned_unknown_cannot_be_cleared_by_model_or_unrelated_success(resolved):
    seen = []

    @tool(response_format="content_and_artifact")
    def source(number: int):
        """요청한 자료의 근거를 확인한다."""
        seen.append(number)
        if number == 1:
            return "근거 없음", ToolOutcome.UNKNOWN
        return "새 조건 확인", ToolOutcome.SUCCEEDED

    sent = []
    model = script(
        [call("source", "original", number=1)],
        [call("source", "again", number=1)],
        [call("lookup", "unrelated")],
        send("early"),
        *([[call("source", "new", number=2)]] if resolved else []),
        "확인했습니다.",
    )
    result, trace = run(model, reader(source), reader(lookup), submit_spec(sent))
    assert not sent and "미확인" in model.ainvoke.await_args_list[4].args[0][-1].text
    assert seen == ([1, 2] if resolved else [1])
    assert trace.tool_calls == (3 if resolved else 2)
    assert result.status == ("completed" if resolved else "partial_failed")
    if not resolved:
        assert "확인하지 못했어요" in result.message


@pytest.mark.parametrize("outcome", [ToolOutcome.UNKNOWN, ToolOutcome.FAILED])
def test_one_source_cannot_verify_another_goal_and_unlock_approval(outcome):
    sent, seen = [], []

    @tool(response_format="content_and_artifact")
    def source(number: int):
        """가상 자료 번호로 조회한다."""
        seen.append(number)
        return "자료", outcome if number == 1 else ToolOutcome.SUCCEEDED

    model = script(
        plan(step("A", "source"), step("B", "source"), step("A 신청", "submit", 1)),
        [call("source", "a", number=1)],
        [call("source", "b", number=2)],
        send("north"),
        "신청했습니다.",
    )
    result, trace = run(model, reader(source), submit_spec(sent), max_model_calls=5)
    assert result.status == "partial_failed" and not sent
    assert seen == [1] and trace.tool_calls == 1
    history = [c.args[0] for c in model.ainvoke.await_args_list]
    assert "가능한 조회 단계는 2" not in history[2][0].text
    assert "구분할 수 없어" in history[3][-1].text
    assert "선행" in history[4][-1].text
