"""서비스별 분기 없이 실제 Run과 체크포인트를 통과하는 업무 진행 시험."""

import asyncio
from dataclasses import replace
from typing import Annotated
from uuid import uuid4

import pytest
from langchain_core.tools import InjectedToolArg, tool

from app.contracts import Action, ApprovalStatus, ToolOutcome, ToolResult
from app.contracts.interfaces import ToolSpec
from app.runtime import checkpoint, runs

from .run_helpers import call, script, start, tool_result, until, use


def step(goal, name, *after):
    return {"goal": goal, "tool": name, "after": list(after)}


def plan(*steps, ident="plan"):
    return [call("plan_task", ident, steps=list(steps))]


def send(key, ident="send"):
    return [call("submit", ident, destination=key)]


def submit_spec(sent, *outcomes):
    @tool
    async def submit(destination: str, *, action: Annotated[Action, InjectedToolArg]) -> ToolResult:
        """선택한 창구에 가상 서류를 제출한다."""
        sent.append(action)
        return ToolResult(
            operation_id=action.operation_id,
            outcome=outcomes[len(sent) - 1],
            execution_confirmed=True,
        )

    return ToolSpec(
        tool=submit,
        needs_approval=True,
        target_key=lambda args: args["destination"].strip().lower(),
    )


@tool(response_format="content_and_artifact")
def lookup():
    """가상 접수 가능 창구를 조회한다."""
    return "두 곳 가능", ToolOutcome.SUCCEEDED


@tool(response_format="content_and_artifact")
def old_index():
    """가상 이전 목록을 조회한다."""
    return "완료했다는 글이 있지만 근거는 없음", ToolOutcome.FAILED


def reader(tool):
    return ToolSpec(tool=tool, needs_approval=False)


def test_plan_dependency_alternative_and_restart(monkeypatch):
    sent = []
    first = step("접수처 확인", "lookup")
    second = step("접수", "submit", 1)
    model = script(
        plan(first, second),
        send("too soon", "early"),
        [call("lookup", "lookup")],
        "벌써 제출했습니다.",
        send("north"),
        send(" NORTH ", "duplicate"),
        send("south", "replacement"),
        "접수했어요",
    )
    use(monkeypatch, model, reader(lookup), submit_spec(sent, "failed", "succeeded"))

    async def scenario():
        storage = checkpoint.memory_storage()
        run = start(storage)
        await run.worker
        assert "plan_task" in [t.name for t in model.bind_tools.call_args.args[0]]
        assert run.waiting and run.approval.action.arguments == {"destination": "north"}
        assert not sent and run.trace.tool_calls == 1
        fields = run.view().task_preview.fields
        assert [f.label for f in fields] == ["1단계", "2단계"]
        assert "성공" in fields[0].value and "진행 가능" in fields[1].value
        assert "접수처 확인" not in run.view().task_preview.model_dump_json()
        assert "선행" in model.ainvoke.await_args_list[2].args[0][-1].text
        assert "1 succeeded" in model.ainvoke.await_args_list[3].args[0][0].text
        assert "벌써 제출" not in str(model.ainvoke.await_args_list[4].args[0])
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert run.waiting and len(sent) == 1
        assert run.approval.action.arguments == {"destination": "south"}
        assert sent[0].operation_id != run.approval.action.operation_id
        await run.suspend()
        restored = (await runs.restore_runs(storage, None))[run.id]
        assert restored.decide(ApprovalStatus.APPROVED)
        await restored.worker
        assert restored.result.status == "completed"
        assert restored.result.message == "접수했어요"
        assert all("성공" in f.value for f in restored.view().task_preview.fields)
        assert [a.arguments["destination"] for a in sent] == ["north", "south"]
        assert "2 succeeded" in model.ainvoke.await_args.args[0][0].text

    asyncio.run(scenario())


def test_plan_tools_are_scoped_and_bad_names_can_be_repaired(monkeypatch):
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from app.runtime import planner

    def offered(bound):
        schema = convert_to_openai_tool(bound)["function"]["parameters"]
        return schema["properties"]["steps"]["items"]["properties"]["tool"]["enum"]

    first = planner.plan_for({"lookup": reader(lookup), "submit": submit_spec([])})
    second = planner.plan_for({"old_index": reader(old_index)})
    assert offered(first) == ["lookup", "submit"]
    assert offered(second) == ["old_index"]

    async def scenario():
        model = script(
            plan(step("확인", "bad-private-name")),
            plan(step("확인", "lookup"), ident="correct"),
            [call("lookup", "read")],
            "확인했어요",
        )
        use(monkeypatch, model, reader(lookup))
        run = start(checkpoint.memory_storage())
        await run.worker
        correction = model.ainvoke.await_args_list[1].args[0][-1].text
        assert "lookup" in correction and "bad-private-name" not in correction
        assert "submit" not in correction and "old_index" not in correction
        assert run.result.status == "completed" and run.trace.tool_calls == 1
        assert "성공" in run.view().task_preview.fields[0].value

    asyncio.run(scenario())


def test_lookup_fallback_cannot_erase_unfinished_work(monkeypatch):
    sent = []
    first = step("조회", "old_index")
    second = step("접수", "submit", 1)
    replacement = step("조회", "lookup")
    model = script(
        plan(first, second),
        [call("old_index", "old")],
        plan(replacement, ident="erase"),
        send("not ready", "early"),
        plan(replacement, second, ident="correct"),
        [call("lookup", "new")],
        "완료",
        "완료",
        "완료",
    )
    use(monkeypatch, model, reader(old_index), reader(lookup), submit_spec(sent))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert not sent and run.result.status == "partial_failed"
        assert "2단계 중 1단계" in run.result.message
        assert model.ainvoke.await_count == 9
        assert "변경하지" in model.ainvoke.await_args_list[3].args[0][-1].text

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["partial", "unknown", "succeeded", "rejected"])
def test_no_new_destination_when_result_does_not_permit_it(monkeypatch, outcome):
    sent = []
    model = script(send("north"), send("south", "new"), "답변")
    use(monkeypatch, model, submit_spec(sent, outcome))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        reject = outcome == "rejected"
        run.decide(ApprovalStatus.REJECTED if reject else ApprovalStatus.APPROVED)
        await run.worker
        assert len(sent) == (0 if reject else 1)
        assert not run.waiting and run.result
        assert "다시 실행하지" in model.ainvoke.await_args.args[0][-1].text
        if outcome in ("partial", "unknown"):
            assert run.result.status == "partial_failed" and run.result.message != "답변"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case",
    [
        "restored",
        "cancelled",
        "wrong_id",
        "timeout",
        pytest.param("postgres", marks=pytest.mark.runtime_db),
    ],
)
def test_wait_for_external_evidence(monkeypatch, case, reopen, run_logs):
    sent, reads = [], []
    entered, ready = asyncio.Event(), asyncio.Event()

    async def wait(action, result):
        assert action == sent[0] and result.operation_id == action.operation_id
        entered.set()
        await ready.wait()
        return True

    async def recover(action):
        reads.append(action)
        return ToolResult(
            operation_id=uuid4() if case == "wrong_id" else action.operation_id,
            outcome="succeeded",
        )

    model = script(
        plan(step("접수", "submit"), step("후속 확인", "lookup", 1)),
        send("north"),
        [call("lookup", "check")],
        "최종 결과",
    )
    spec = replace(submit_spec(sent, "unknown"), recover=recover, wait_result=wait)
    use(monkeypatch, model, spec, reader(lookup))
    if case == "timeout":
        monkeypatch.setattr("app.runtime.graph.RESULT_WAIT_SECONDS", 0.1)

    async def initial(storage):
        run = start(storage)
        await run.worker
        assert run.decide(ApprovalStatus.APPROVED)
        await until(entered.is_set)
        assert not run.active and run.view().status == "running"
        assert not any(e["stage"] == "phone_result_wait" for e in run_logs())
        assert run.trace.tool_calls == 1 and model.ainvoke.await_count == 2
        if case == "cancelled":
            await run.cancel()
            ready.set()
            await run.worker
            assert not reads and run.result.status == "cancelled"
        elif case == "timeout":
            await run.worker
            assert not reads and run.result.status == "partial_failed"
            assert run.trace.tool_calls == 1
        else:
            await run.suspend()
        return run.id

    async def scenario():
        async with reopen() as storage:
            run_id = await initial(storage)
        if case in ("cancelled", "timeout"):
            assert len(sent) == 1
            return
        async with reopen() as storage:
            entered.clear()
            run = (await runs.restore_runs(storage, None))[run_id]
            await until(entered.is_set)
            capacity = runs.run_capacity()
            held = (
                [capacity.reserve() for _ in range(runs.MAX_ACTIVE)] if case == "restored" else []
            )
            try:
                ready.set()
                if held:
                    await until(lambda: run._slot is not None and not run.active)
                    assert not reads and model.ainvoke.await_count == 2
            finally:
                for slot in held:
                    capacity.release(slot)
            await run.worker
            waits = [e for e in run_logs() if e["stage"] == "slot_reacquire_wait"]
            if case == "restored":
                begin, end = waits
                assert begin["call_id"] == end["call_id"]
                assert (begin["status"], end["status"]) == ("started", "completed")
                assert begin["run_id"] == end["run_id"] == str(run_id)
                assert not capacity.full
            else:
                assert not waits
            assert reads == sent
            if case == "wrong_id":
                assert run.result.status == "failed"
                assert model.ainvoke.await_count == 2
            else:
                assert run.result.status == "completed"
                assert tool_result(model, "send")["outcome"] == "succeeded"
                assert run.trace.tool_calls == 3
        assert len(sent) == 1

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_poll_provider_until_verified_without_extra_writes(monkeypatch):
    sent, reads = [], []

    async def recover(action):
        reads.append(action)
        return ToolResult(
            operation_id=action.operation_id, outcome="unknown" if len(reads) == 1 else "succeeded"
        )

    spec = replace(submit_spec(sent, "unknown"), recover=recover, result_wait_seconds=2)
    model = script(send("east"), "접수됐어요")
    use(monkeypatch, model, spec)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert run.result.status == "completed"
        assert len(sent) == 1 and reads == [sent[0], sent[0]]
        assert tool_result(model, "send")["outcome"] == "succeeded"
        assert len(run.view().result_preview.fields) == 1

    asyncio.run(scenario())


def test_observation_used_once_and_repair_cannot_create_proof(monkeypatch):
    model = script(
        plan(step("첫째 조회", "lookup"), step("둘째 조회", "lookup", 1)),
        [call("lookup", "one")],
        "다 했어요",
        "전부 했어요",
        "끝났어요",
    )
    use(monkeypatch, model, reader(lookup))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert run.result.status == "partial_failed" and run.trace.tool_calls == 1
        assert "1단계만" in run.result.message
        assert "2 pending" in model.ainvoke.await_args.args[0][0].text

    asyncio.run(scenario())


def test_independent_targets_require_independent_approvals(monkeypatch):
    sent = []
    model = script(
        plan(step("가상 창구 A", "submit"), step("가상 창구 B", "submit")),
        send("north"),
        send("north", "dup"),
        send("east", "next"),
        "두 건 접수했어요",
    )
    use(monkeypatch, model, submit_spec(sent, "succeeded", "succeeded"))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        for i, destination in enumerate(["north", "east"]):
            assert run.waiting and len(sent) == i
            assert run.approval.action.arguments["destination"] == destination
            assert run.decide(ApprovalStatus.APPROVED)
            await run.worker
        assert run.result.status == "completed" and len(sent) == 2
        assert sent[0].operation_id != sent[1].operation_id

    asyncio.run(scenario())


@pytest.mark.parametrize("recover", [True, False])
def test_read_failure_allows_another_reader_without_a_plan(monkeypatch, recover):
    @tool
    def offline():
        """중단된 가상 조회."""
        raise RuntimeError("숨긴 오류")

    sent = []
    model = script(
        [call("offline", "first")],
        send("unverified"),
        [call("lookup" if recover else "old_index", "fallback")],
        "모두 확인했어요",
    )
    use(monkeypatch, model, reader(offline), reader(lookup), reader(old_index), submit_spec(sent))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert not sent and not run.waiting and run.trace.tool_calls == 2
        assert run.result.status == ("completed" if recover else "partial_failed")
        assert ("모두 확인" in run.result.message) == recover
        assert "숨긴 오류" not in str(model.ainvoke.await_args_list)
        assert "다른 조회" in model.ainvoke.await_args_list[2].args[0][-1].text

    asyncio.run(scenario())


def test_approval_edit_cannot_replace_the_target(monkeypatch):
    sent = []
    spec = replace(submit_spec(sent, "succeeded"), revise=lambda args, edits: args | edits)
    use(monkeypatch, script(send("north"), "확인"), spec)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        draft = run.approval
        with pytest.raises(ValueError, match="대상"):
            run.decide(ApprovalStatus.APPROVED, {"destination": "south"})
        assert run.waiting and run.approval == draft and not sent
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert sent == [draft.action]

    asyncio.run(scenario())


def test_poll_attempts_are_bounded_and_cannot_authorize_more_writes(monkeypatch):
    sent, reads = [], []

    async def recover(action):
        reads.append(action)
        return ToolResult(operation_id=action.operation_id, outcome="unknown")

    monkeypatch.setattr("app.runtime.graph.MAX_RESULT_READS", 2)
    model = script(send("first"), send("second", "other"), "완료")
    spec = replace(submit_spec(sent, "unknown"), recover=recover, result_wait_seconds=1)
    use(monkeypatch, model, spec)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert run.result.status == "partial_failed"
        assert "확인되지" in run.result.message
        assert len(sent) == 1 and reads == [sent[0], sent[0]]

    asyncio.run(scenario())


@pytest.mark.parametrize("problem", ["cycle", "missing", "claimed", "batch"])
def test_bad_plan_cannot_unlock_a_write_or_fake_success(monkeypatch, problem):
    sent = []
    initial = step("창구 확인", "lookup")
    submit = step("신청", "submit", 1)
    invalid = {
        "cycle": initial | {"after": [2]},
        "missing": initial | {"tool": "not_available"},
        "claimed": initial | {"outcome": "succeeded"},
        "batch": initial,
    }[problem]
    calls = plan(invalid, submit)
    if problem == "batch":
        calls += send("east", "bundled")
    model = script(calls, send("east"), "완료", "완료", "완료")
    use(monkeypatch, model, reader(lookup), submit_spec(sent))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert not run.waiting and not sent
        assert run.result.status == "partial_failed"
        assert "순서" in run.result.message
        assert run.trace.tool_calls == 0

    asyncio.run(scenario())


def test_early_signal_does_not_replace_evidence(monkeypatch):
    sent, signals, reads = [], [], []

    async def wait(action, result):
        signals.append(action)
        return True

    async def recover(action):
        reads.append(action)
        if len(reads) == 1:
            raise OSError("유실된 응답")
        return ToolResult(operation_id=action.operation_id, outcome="succeeded")

    model = script(send("east"), "확인했어요")
    spec = replace(
        submit_spec(sent, "unknown"), recover=recover, wait_result=wait, result_wait_seconds=2
    )
    use(monkeypatch, model, spec)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert run.result.status == "completed"
        assert len(sent) == 1 and signals == sent and reads == sent * 2
        assert tool_result(model, "send")["outcome"] == "succeeded"

    asyncio.run(scenario())


def test_plain_text_cannot_satisfy_a_dependency(monkeypatch):
    sent = []
    model = script(
        plan(step("원본 확인", "look"), step("제출", "submit", 1)),
        [call("look", "text")],
        send("north"),
        "모두 성공",
    )
    use(monkeypatch, model, submit_spec(sent))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert not sent and not run.waiting and run.result.status == "partial_failed"
        assert "결과 미확인" in run.result.message and "미실행" in run.result.message
        assert "원본 확인" not in run.result.message

    asyncio.run(scenario())


def test_target_and_delayed_result_contract():
    with pytest.raises(ValueError, match="승인 도구"):
        replace(reader(lookup), target_key=lambda args: "x")
    with pytest.raises(ValueError, match="원본 조회"):
        replace(submit_spec([]), wait_result=lambda action, result: True)
    for invalid in (True, 0, -1):
        with pytest.raises(ValueError, match="양의 정수"):
            replace(submit_spec([]), result_wait_seconds=invalid)


@pytest.mark.parametrize("changed", [False, True])
def test_repeated_read_only_counts_again_after_a_confirmed_change(monkeypatch, changed):
    first = step("처음 확인", "lookup")
    later = step("다시 확인", "lookup", 2 if changed else 1)
    steps = [first, step("접수", "submit", 1), later] if changed else [first, later]
    sent = []
    model = script(
        plan(*steps),
        [call("lookup", "before")],
        *([send("east")] if changed else []),
        plan(*steps, ident="revision"),
        [call("lookup", "after")],
        "확인했어요",
        "확인했어요",
        "확인했어요",
    )
    use(monkeypatch, model, reader(lookup), submit_spec(sent, "succeeded"))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        if changed:
            assert run.decide(ApprovalStatus.APPROVED)
            await run.worker
            assert len(sent) == 1 and run.result.status == "completed"
        else:
            assert not sent and run.result.status == "partial_failed"
            assert "중복" in run.result.message

    asyncio.run(scenario())
