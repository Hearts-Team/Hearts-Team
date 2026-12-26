"""승인이 필요한 도구의 중단과 재개. 전화가 아닌 가상 도구로 runtime이 도구 이름을 모르는지 확인한다.

HEARTS_TEST_DATABASE_URL이 있으면 같은 재시작 시나리오를 PostgreSQL에서도 실행한다.
"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolArg, tool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from pydantic import ValidationError

from app.contracts import (
    Action,
    ApprovalField,
    ApprovalInput,
    ApprovalPreview,
    ApprovalStatus,
    Scope,
    TaskStatus,
    ToolResult,
)
from app.contracts.interfaces import ActionConflict, ToolSpec
from app.runtime import AgentRuntime, checkpoint, graph, runs
from app.runtime.router import DecideRun, decide_run

DATABASE = os.getenv("HEARTS_TEST_DATABASE_URL", "")


@pytest.fixture(
    params=[
        "memory",
        pytest.param(
            "postgres",
            marks=[pytest.mark.runtime_db, pytest.mark.skipif(not DATABASE, reason="DB 주소 없음")],
        ),
    ]
)
def reopen(request, monkeypatch):
    """호출할 때마다 서버를 새로 시작한 것처럼 저장소를 다시 연다."""
    if request.param == "postgres":
        monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)

        @asynccontextmanager
        async def postgres():
            async with checkpoint.open_storage() as storage:
                # 메모리 저장소로 대체되면 DB 복원 시험을 통과시키지 않는다.
                assert isinstance(storage.saver, AsyncPostgresSaver)
                assert isinstance(storage.store, AsyncPostgresStore)
                yield storage

        return postgres

    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    return same


class Bank:
    """외부 서비스 대역. 실제로 몇 번 보냈는지 센다."""

    def __init__(self):
        self.sent = []
        self.block = False
        self.error = None

    def spec(self, *, recover=True, wrong_operation=False):
        @tool
        async def pay(
            amount: int, memo: str = "", *, action: Annotated[Action, InjectedToolArg]
        ) -> ToolResult:
            """돈을 보낸다."""
            self.sent.append(action)
            if self.error:
                raise self.error
            if self.block:
                await asyncio.Future()
            return ToolResult(
                operation_id=uuid4() if wrong_operation else action.operation_id,
                outcome="succeeded",
                data={"amount": amount},
            )

        async def check(action):
            return ToolResult(
                operation_id=action.operation_id, outcome="succeeded", data={"checked": True}
            )

        return ToolSpec(tool=pay, needs_approval=True, recover=check if recover else None)


@tool
def look() -> str:
    """잔액을 조회한다."""
    return "잔액 100원"


def call(name="pay", id="p1", **args):
    return {"name": name, "args": args, "id": id}


def script(*replies):
    model = Mock(spec=BaseChatModel)
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(content=r) if isinstance(r, str) else AIMessage(content="", tool_calls=r)
            for r in replies
        ]
    )
    return model


@pytest.fixture
def bank():
    return Bank()


def use(monkeypatch, model, *specs):
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    tools = [*specs, ToolSpec(tool=look, needs_approval=False)]
    monkeypatch.setattr(runs.Run, "_tools", lambda self: (tools, []))


def start(storage):
    return runs.Run(
        "보내 줘", "mock", Scope(user_id=uuid4(), assistant_id=uuid4()), storage=storage
    )


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def tool_result(model, call_id="p1"):
    messages = model.ainvoke.await_args_list[-1].args[0]
    (message,) = [m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == call_id]
    return json.loads(message.text)


def test_approval_flag_is_required_and_needs_a_checkpointer(bank):
    with pytest.raises(TypeError):
        ToolSpec(tool=look)
    with pytest.raises(ValueError, match="checkpointer"):
        AgentRuntime(script(), tools=[bank.spec()])
    with pytest.raises(ValueError, match="승인 도구"):
        ToolSpec(tool=look, needs_approval=False, preview=Mock())
    with pytest.raises(ValueError, match="결과 조회"):
        replace(bank.spec(recover=False), retry_on_unknown=False)


@pytest.mark.parametrize("call_id", [None, "", "first"], ids=["missing", "empty", "duplicate"])
@pytest.mark.parametrize("approval", [False, True], ids=["reads", "read-and-approval"])
def test_invalid_call_id_rejects_whole_turn(monkeypatch, bank, call_id, approval):
    @tool
    def balance() -> str:
        """가상 잔액을 조회한다."""
        pytest.fail("두 번째 호출 ID가 잘못되면 먼저 요청한 조회도 실행하면 안 됩니다.")

    second = call("pay", call_id, amount=3) if approval else call("balance", call_id)
    model = script([call("balance", "first"), second])
    use(monkeypatch, model, bank.spec(), ToolSpec(tool=balance, needs_approval=False))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert run.view().status == TaskStatus.FAILED
        assert "도구 호출 ID" in run.result.message
        assert run.approval is None and not bank.sent
        assert run.summary.tool_calls == 0 and model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_preview_is_built_from_checked_arguments_and_never_executed(monkeypatch, bank):
    def preview(action):
        amount = action.arguments["amount"]
        action.arguments["amount"] = 999  # 카드 작성 코드가 실행 원본을 바꾸면 안 된다.
        return ApprovalPreview(
            title="이체 확인",
            fields=(ApprovalField(label="보낼 금액", value=f"{amount}원"),),
            inputs=(ApprovalInput(key="memo", label="메모", max_length=8),),
        )

    model = script([call(amount=3)], "보냈어요")

    def revise(arguments, edits):
        if edits.get("memo") == "위조":
            arguments["amount"] = 999
        return arguments | edits

    spec = replace(
        bank.spec(),
        prepare=lambda args: args | {"amount": 4},
        preview=preview,
        revise=revise,
    )
    use(monkeypatch, model, spec)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await until(lambda: run.waiting)
        first = run.view()
        assert first.approval.preview.fields[0].value == "4원"
        response = first.model_dump(mode="json")["approval"]
        decision = {"approval_id": response["approval_id"], "approve": True}
        for field in ("preview", "action"):
            with pytest.raises(ValidationError):
                DecideRun.model_validate(decision | {field: response[field]})
        for edits in ({"amount": "999"}, {"memo": "a" * 9}, {"memo": "위조"}):
            with pytest.raises(ValueError):
                run.decide(ApprovalStatus.APPROVED, edits)
            assert run.view() == first
        assert run.decide(ApprovalStatus.APPROVED, {"memo": "선물"})
        await run.worker

    asyncio.run(scenario())
    assert bank.sent[0].arguments == {"amount": 4, "memo": "선물"}
    assert "이체 확인" not in str(model.ainvoke.await_args)


def test_broken_preview_never_shows_raw_arguments_or_leaks_errors(monkeypatch, bank, caplog):
    model = script([call(amount=3)], "처리 중단")
    use(monkeypatch, model, replace(bank.spec(), preview=Mock(side_effect=ValueError("가상 원문"))))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        assert run.approval is None and not run.waiting and not bank.sent
        assert run.result.message == "처리 중단"

    asyncio.run(scenario())
    assert "가상 원문" not in str(model.ainvoke.await_args) + caplog.text


def test_restore_legacy_waiting_run_without_previews(monkeypatch, bank):
    use(monkeypatch, script([call(amount=3)], "거절 확인"), bank.spec())

    async def scenario():
        storage = checkpoint.memory_storage()
        run = start(storage)
        await run.worker
        await run.suspend()
        item = await storage.store.aget(runs.RUNS, str(run.id))
        previous = dict(item.value)
        previous.pop("previews")
        await storage.store.aput(runs.RUNS, str(run.id), previous)

        restored = (await runs.restore_runs(storage, None))[run.id]
        view = restored.view()
        assert view.progress_preview.stage == "waiting_approval"
        assert view.task_preview.fields == ()
        assert view.approval == run.approval
        assert restored.decide(ApprovalStatus.REJECTED)
        await restored.worker
        assert restored.view().result_preview.notice
        assert not bank.sent

    asyncio.run(scenario())


def test_restart_while_waiting_then_approve(reopen, monkeypatch, bank):
    model = script([call(amount=3)], [call("look", "l1")], "보냈어요")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)
            assert not run.active and not bank.sent
            first = run.view()
            assert first.status == TaskStatus.WAITING_APPROVAL
            assert first.progress_preview.stage == "waiting_approval"
            assert first.result_preview is None
            assert first.approval.action.arguments == {"amount": 3, "memo": ""}
            await run.suspend()

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.view() == first
            assert model.ainvoke.await_count == 1 and not bank.sent
            with pytest.raises(ValueError):
                restored.decide(ApprovalStatus.APPROVED, {"memo": "변경"})
            assert restored.view() == first
            assert restored.decide(ApprovalStatus.APPROVED)
            assert not restored.decide(ApprovalStatus.APPROVED)
            await until(lambda: restored.result)
            assert restored.result.message == "보냈어요"
            assert [field.outcome for field in restored.view().result_preview.fields] == [
                "succeeded",
                "unknown",
            ]
            # 재시작 전 이벤트와 순번이 그대로 이어진다.
            events = [json.loads(e[6:]) for e in restored.events if e.startswith("data: ")]
            assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
            assert events[-1]["event_type"] == "task_completed"
            assert (events[-1]["model_calls"], events[-1]["tool_calls"]) == (3, 2)
            await until(lambda: restored.worker.done())
            assert run.id not in await runs.restore_runs(storage, None)

    asyncio.run(scenario())
    assert [a.operation_id for a in bank.sent] == [bank.sent[0].operation_id]
    assert tool_result(model)["data"] == {"amount": 3}


@pytest.mark.parametrize("recover", ["succeeded", "failed", "unavailable", "error", "unknown"])
def test_restart_during_execution_never_repeats_it(reopen, monkeypatch, bank, recover):
    model = script([call(amount=3)], "확인했어요")
    checked = []

    async def check(action):
        checked.append(action)
        if recover == "error":
            raise OSError("private-detail")
        return ToolResult(operation_id=action.operation_id, outcome=recover, data={"checked": True})

    use(
        monkeypatch,
        model,
        replace(bank.spec(), recover=None if recover == "unavailable" else check),
    )
    bank.block = True

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)
            run.decide(ApprovalStatus.APPROVED)
            await until(lambda: bank.sent)
            await run.suspend()
            assert run.result is None

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await until(lambda: restored.result or restored.waiting)
            assert checked == ([] if recover == "unavailable" else [run.approval.action])
            if recover not in {"succeeded", "failed"}:
                assert restored.view().status == TaskStatus.WAITING_APPROVAL
                assert restored.approval.recovery_reason == "unknown_outcome"
                assert restored.approval.approval_id != run.approval.approval_id
                assert restored.approval.action == run.approval.action
                assert model.ainvoke.await_count == 1
                assert "private-detail" not in restored.view().model_dump_json()
                assert restored.decide(ApprovalStatus.REJECTED)
            await restored.worker
            assert restored.result.status == TaskStatus.COMPLETED
            if recover not in {"succeeded", "failed"}:
                assert "이전 요청" in restored.view().result_preview.notice

    asyncio.run(scenario())
    assert len(bank.sent) == 1
    result = tool_result(model)
    if recover in {"succeeded", "failed"}:
        assert result["outcome"] == recover and result["data"] == {"checked": True}
    else:
        assert result["outcome"] == "unknown"


def test_restart_during_approved_retry_never_offers_a_third_send(reopen, monkeypatch, bank):
    model = script([call(amount=3)], "처리 여부를 확인할 수 없어요.")
    use(monkeypatch, model, bank.spec(recover=False))
    bank.error = TimeoutError()

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            action = run.approval.action
            assert run.decide(ApprovalStatus.APPROVED)
            await run.worker
            assert run.waiting and run.approval.recovery_reason == "unknown_outcome"
            bank.error = None
            bank.block = True
            assert run.decide(ApprovalStatus.APPROVED)
            await until(lambda: len(bank.sent) == 2)
            await run.suspend()

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await restored.worker
            assert restored.view().status == TaskStatus.COMPLETED
            assert not restored.decide(ApprovalStatus.APPROVED)
            assert bank.sent == [action, action]
            assert tool_result(model)["outcome"] == "unknown"

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
def test_decision_not_acknowledged_when_save_stops(monkeypatch, bank, failure):
    use(monkeypatch, script([call(amount=3)]), bank.spec())

    async def fail():
        raise failure

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        monkeypatch.setattr(run, "_save", fail)
        body = DecideRun(approval_id=run.approval.approval_id, approve=True)
        with pytest.raises(HTTPException) as exc:
            await asyncio.wait_for(decide_run(body, run), timeout=5)
        assert exc.value.status_code == 503
        assert not bank.sent

    asyncio.run(scenario())


@pytest.mark.parametrize("signal", ["cancelled", "exception"])
def test_decision_not_acknowledged_when_save_signal_fails(monkeypatch, bank, signal):
    use(monkeypatch, script([call(amount=3)]), bank.spec())

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker

        async def fail_signal():
            if signal == "cancelled":
                run._saved.cancel()
            else:
                run._saved.set_exception(OSError())
            await asyncio.Future()  # worker가 끝나기 전에 저장 신호만으로 판정한다.

        monkeypatch.setattr(run, "_save", fail_signal)
        body = DecideRun(approval_id=run.approval.approval_id, approve=True)
        try:
            with pytest.raises(HTTPException) as exc:
                await asyncio.wait_for(decide_run(body, run), timeout=5)
            assert exc.value.status_code == 503
            assert not bank.sent
        finally:
            await run.cancel()

    asyncio.run(scenario())


def test_disconnected_request_does_not_cancel_decision(monkeypatch, bank):
    use(monkeypatch, script([call(amount=3)], "완료"), bank.spec())

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        saving, resume = asyncio.Event(), asyncio.Event()
        save = run._save

        async def delay():
            saving.set()
            await resume.wait()
            await save()

        monkeypatch.setattr(run, "_save", delay)
        body = DecideRun(approval_id=run.approval.approval_id, approve=True)
        request = asyncio.create_task(decide_run(body, run))
        async with asyncio.timeout(5):
            await saving.wait()
            assert not request.done() and not bank.sent
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            resume.set()
            await run.worker
        assert run.result.status == TaskStatus.COMPLETED
        assert len(bank.sent) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["before_resume", "in_approve"])
def test_crash_after_decision_requires_fresh_approval_of_saved_edits(
    reopen, monkeypatch, bank, stage
):
    """저장한 수정값을 다시 보여 주되 이전 승인만으로 실행하지 않는다."""
    model = script([call(amount=3)], "보냈어요")

    def revise(arguments, edits):
        if edits.keys() != {"memo"}:
            raise ValueError("메모만 수정할 수 있습니다.")
        return arguments | edits

    use(monkeypatch, model, replace(bank.spec(), revise=revise))

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)
            await until(lambda: run.worker.done())

            reached = asyncio.Event()
            approve = AgentRuntime._approve

            async def interrupt(state=None):
                # 그래프에 이전 결정이 기록됐지만 아직 execute에 넘어가지 않은 경우.
                if stage == "in_approve":
                    await approve(state)
                reached.set()
                await asyncio.Future()

            with monkeypatch.context() as patch:
                if stage == "in_approve":
                    patch.setattr(AgentRuntime, "_approve", staticmethod(interrupt))
                else:
                    patch.setattr(run, "_unsafe_checkpoint", interrupt)
                assert run.decide(ApprovalStatus.APPROVED, {"memo": "수정한 메모"})
                await until(reached.is_set)
                run.suspending = True  # 종료 처리를 건너뛰어 강제 종료를 재현한다.
                run.worker.cancel()
                await run.worker
            assert await run.wait_saved()
            assert not bank.sent

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await until(lambda: restored.waiting or restored.result)
            assert restored.view().status == TaskStatus.WAITING_APPROVAL
            approval = restored.approval
            assert approval.status == ApprovalStatus.PENDING
            assert approval.recovery_reason == "unconfirmed_decision"
            assert approval.approval_id != run.approval.approval_id
            assert approval.action == run.approval.action
            assert model.ainvoke.await_count == 1 and not bank.sent
            await restored.suspend()

        async with reopen() as storage:
            pending = (await runs.restore_runs(storage, None))[run.id]
            assert pending.waiting and pending.approval == approval and not bank.sent
            for id_, edits, code in (
                (run.approval.approval_id, None, 409),
                (approval.approval_id, {"memo": "다른 메모"}, 422),
            ):
                with pytest.raises(HTTPException) as exc:
                    await decide_run(DecideRun(approval_id=id_, approve=True, edits=edits), pending)
                assert exc.value.status_code == code
                assert pending.waiting and pending.approval == approval and not bank.sent
            await decide_run(DecideRun(approval_id=approval.approval_id, approve=True), pending)
            await pending.worker
            assert pending.result.status == TaskStatus.COMPLETED
            assert bank.sent == [approval.action]

    asyncio.run(scenario())
    assert len(bank.sent) == 1
    assert bank.sent[0].arguments == {"amount": 3, "memo": "수정한 메모"}


def test_restored_edits_never_fall_back_to_the_old_draft(monkeypatch, bank):
    model = script([call(amount=3)])
    use(monkeypatch, model, replace(bank.spec(), revise=lambda args, edits: args | edits))

    async def scenario():
        storage = checkpoint.memory_storage()
        run = start(storage)
        await run.worker
        monkeypatch.setattr(run, "_unsafe_checkpoint", asyncio.Event().wait)
        assert run.decide(ApprovalStatus.APPROVED, {"memo": "수정한 메모"})
        assert await run.wait_saved()
        await run.suspend()
        # 재기동한 버전의 도구가 수정 규격을 더 이상 지원하지 않는다.
        use(monkeypatch, model, bank.spec())
        restored = (await runs.restore_runs(storage, None))[run.id]
        await restored.worker
        assert restored.result.status == TaskStatus.FAILED
        assert not bank.sent and model.ainvoke.await_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("approve_first", [True, False], ids=["approve", "reject"])
def test_multiple_approvals_require_a_fresh_call_and_decision(
    reopen, monkeypatch, bank, approve_first
):
    notices = []

    @tool
    async def notify(text: str, *, action: Annotated[Action, InjectedToolArg]) -> ToolResult:
        """가상 알림을 보낸다."""
        notices.append((action.operation_id, text))
        return ToolResult(operation_id=action.operation_id, outcome="succeeded")

    model = script(
        [call(amount=3), call("notify", "old", text="초안")],
        [call("notify", "new", text="최종 안내")],
        "완료",
    )
    # 등록 순서와 요청 순서를 반대로 두어 첫 번째 요청부터 승인하는지 확인한다.
    use(monkeypatch, model, ToolSpec(tool=notify, needs_approval=True), bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            first = run.approval
            assert first.action.tool_name == "pay" and not bank.sent and not notices
            decision = DecideRun(approval_id=first.approval_id, approve=approve_first)
            await decide_run(decision, run)
            await run.worker
            second = run.approval
            assert run.waiting and second.approval_id != first.approval_id
            assert second.action.operation_id != first.action.operation_id
            assert second.action.tool_name == "notify"
            assert second.action.arguments == {"text": "최종 안내"}
            expected_payments = [first.action] if approve_first else []
            assert bank.sent == expected_payments and not notices
            await run.suspend()

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.approval == second
            with pytest.raises(HTTPException) as exc:
                await decide_run(decision, restored)
            assert exc.value.status_code == 409 and not notices
            await decide_run(DecideRun(approval_id=second.approval_id, approve=True), restored)
            await restored.worker
            assert restored.result.status == TaskStatus.COMPLETED
            assert bank.sent == expected_payments
            assert notices == [(second.action.operation_id, "최종 안내")]

    asyncio.run(scenario())
    replies = [m for m in model.ainvoke.await_args_list[1].args[0] if isinstance(m, ToolMessage)]
    assert [(m.tool_call_id, m.name) for m in replies] == [("old", "notify"), ("p1", "pay")]
    assert "보류" in replies[0].text
    assert tool_result(model)["outcome"] == ("succeeded" if approve_first else "failed")
    assert tool_result(model, "new")["outcome"] == "succeeded"


@pytest.mark.parametrize("status", ["rejected", "expired"])
def test_refusal_returns_to_the_model_without_running(reopen, monkeypatch, bank, status):
    if status == "expired":
        monkeypatch.setattr(graph, "APPROVAL_TTL", timedelta(seconds=0.05))
    # 거절 뒤 모델이 같은 도구를 다시 요청해도 승인을 다시 묻지 않는다.
    model = script([call(amount=3)], [call(id="p2", amount=3)], "보내지 않았어요")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            if status == "rejected":
                await until(lambda: run.waiting)
                run.decide(ApprovalStatus.REJECTED)
            await until(lambda: run.result)
            await until(lambda: run.worker.done())
            assert run.result.message == "보내지 않았어요"
            assert run.view().approval.status == status
            result = run.view().result_preview
            assert (
                result.fields == ()
                and ("거절" if status == "rejected" else "만료") in result.notice
            )

    asyncio.run(scenario())
    assert not bank.sent
    result = tool_result(model)
    assert result["outcome"] == "failed" and result["data"] == {"approval": status}
    assert "이미 처리한 요청" in model.ainvoke.await_args.args[0][-1].text


def test_other_calls_wait_for_the_approved_result(reopen, monkeypatch, bank):
    model = script([call("look", "l1"), call(amount=3)], "완료")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)
            run.decide(ApprovalStatus.APPROVED)
            await until(lambda: run.result)
            await until(lambda: run.worker.done())

    asyncio.run(scenario())
    held = next(
        m
        for m in model.ainvoke.await_args.args[0]
        if isinstance(m, ToolMessage) and m.tool_call_id == "l1"
    )
    assert "보류" in held.text and len(bank.sent) == 1


@pytest.mark.parametrize(
    "status", [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED]
)
def test_approval_result_survives_missing_deferred_tool(reopen, monkeypatch, bank, status):
    model = script([call("look", "query"), call("pay", "transfer", amount=3)], "완료")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            assert run.waiting and not bank.sent
            await run.suspend()

        # 재개 시 조회 후보가 달라져도 보류했던 조회를 다시 찾거나 실행하지 않는다.
        monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.decide(status)
            await restored.worker
            assert restored.result.status == TaskStatus.COMPLETED
            expected_calls = 1 if status == ApprovalStatus.APPROVED else 0
            assert restored.summary.tool_calls == len(bank.sent) == expected_calls

    asyncio.run(scenario())
    assert model.ainvoke.await_count == 2
    replies = [m for m in model.ainvoke.await_args.args[0] if isinstance(m, ToolMessage)]
    assert [(m.tool_call_id, m.name) for m in replies] == [("query", "look"), ("transfer", "pay")]
    assert "보류" in replies[0].text
    result = tool_result(model, "transfer")
    if status == ApprovalStatus.APPROVED:
        assert result["outcome"] == "succeeded" and result["data"] == {"amount": 3}
    else:
        assert result["outcome"] == "failed" and result["data"] == {"approval": status.value}


@pytest.mark.parametrize("wrong_operation", [False, True])
def test_invalid_arguments_and_unverified_result(reopen, monkeypatch, bank, wrong_operation):
    if not wrong_operation:
        bank.error = RuntimeError("private-detail")
    model = script([call(amount="많이")], [call(id="p2", amount=3)], "확인하지 못했어요")
    use(monkeypatch, model, bank.spec(recover=False, wrong_operation=wrong_operation))

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)  # 잘못된 인자로는 승인을 묻지 않는다.
            assert model.ainvoke.await_count == 2
            original = run.approval
            assert run.decide(ApprovalStatus.APPROVED)
            await run.worker
            assert run.waiting and run.approval.recovery_reason == "unknown_outcome"
            assert run.approval.approval_id != original.approval_id
            assert run.approval.action == original.action
            assert bank.sent == [original.action] and model.ainvoke.await_count == 2
            assert run.decide(ApprovalStatus.EXPIRED)
            await run.worker
            assert run.result.status == TaskStatus.COMPLETED
            events = [json.loads(e[6:]) for e in run.events if e.startswith("data: ")]
            assert [
                (e["event_type"], e["tool_outcome"]) for e in events if "tool_outcome" in e
            ] == [("tool_failed", "unknown")]

    asyncio.run(scenario())
    result = tool_result(model, "p2")
    assert result["outcome"] == "unknown" and "private-detail" not in str(result)
    assert len(bank.sent) == 1


@pytest.mark.parametrize("delayed", [False, True], ids=["immediate", "before-retry"])
def test_known_result_after_lost_response_prevents_resend(monkeypatch, bank, delayed):
    bank.error = TimeoutError()
    checked = []

    async def check(action):
        checked.append(action)
        if delayed and len(checked) == 1:
            return ToolResult(operation_id=action.operation_id, outcome="unknown")
        return ToolResult(operation_id=action.operation_id, outcome="succeeded")

    model = script([call(amount=3)], "완료")
    use(monkeypatch, model, replace(bank.spec(), recover=check))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        action = run.approval.action
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert checked == [action] and bank.sent == [action]
        if delayed:
            assert run.waiting and run.approval.recovery_reason == "unknown_outcome"
            assert run.decide(ApprovalStatus.APPROVED)
            await run.worker
            assert checked == [action, action] and bank.sent == [action]
        assert run.result.status == TaskStatus.COMPLETED
        assert tool_result(model)["outcome"] == "succeeded"

    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ["operation", "scope"])
def test_conflicting_recovery_blocks_even_an_explicit_retry(monkeypatch, bank, mismatch):
    bank.error = TimeoutError()
    check = AsyncMock()
    model = script([call(amount=3)])
    use(monkeypatch, model, replace(bank.spec(), recover=check))

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        action = run.approval.action
        check.return_value = ToolResult(operation_id=action.operation_id, outcome="unknown")
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert run.approval.recovery_reason == "unknown_outcome"
        if mismatch == "operation":
            check.return_value = ToolResult(operation_id=uuid4(), outcome="succeeded")
        else:
            check.side_effect = ActionConflict("private-detail")
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert bank.sent == [action]
        assert run.result.status == TaskStatus.FAILED
        assert "private-detail" not in run.view().model_dump_json()

    asyncio.run(scenario())


def test_cancel_while_waiting(reopen, monkeypatch, bank):
    model = script([call(amount=3)])
    use(monkeypatch, model, bank.spec())
    save = runs.Run._save

    async def slow_save(run):
        await save(run)
        if run.waiting:
            await asyncio.Future()

    monkeypatch.setattr(runs.Run, "_save", slow_save)

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await until(lambda: run.waiting)
            cancelling = asyncio.create_task(run.cancel())
            await asyncio.sleep(0)  # 취소가 worker를 기다리는 동안 도착한 승인
            assert not run.decide(ApprovalStatus.APPROVED)
            await cancelling
            assert run.result.status == TaskStatus.CANCELLED
            assert run.view().result_preview.status == "cancelled"
            assert run.view().progress_preview is None
            assert not run.decide(ApprovalStatus.APPROVED)
            assert "task_cancelled" in run.events[-1]
            assert run.id not in await runs.restore_runs(storage, None)

    asyncio.run(scenario())
    assert not bank.sent


def test_expirations_wait_for_capacity_and_resume_once(monkeypatch, bank):
    model = script(*[[call(amount=3)] for _ in range(3)], "만료", "만료", "만료")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        storage = checkpoint.memory_storage()
        pending = [start(storage) for _ in range(3)]
        await asyncio.gather(*(run.worker for run in pending))
        for run in pending:
            assert run.waiting
            run.approval = run.approval.model_copy(
                update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
            await run.suspend()

        # 재시작 시 이미 기한이 지난 승인 세 건의 타이머가 같은 차례에 실행된다.
        entered = []
        execute = runs.Run._execute

        async def track(run):
            entered.append(run.id)
            if run.approval is None:
                await asyncio.Future()
            await execute(run)

        monkeypatch.setattr(runs.Run, "_execute", track)
        expired = list((await runs.restore_runs(storage, None)).values())
        busy = [start(storage) for _ in range(runs.MAX_ACTIVE)]
        await until(lambda: all(not run.waiting for run in expired))
        assert entered == [run.id for run in busy]
        assert all(run.approval.status == ApprovalStatus.EXPIRED for run in expired)
        assert all(not run.active and not run.decide(ApprovalStatus.APPROVED) for run in expired)
        assert all(run.view().progress_preview.stage == "queued" for run in expired)

        # 한 자리만 열어도 세 건이 차례로 끝난다.
        await busy[0].cancel()
        await until(lambda: all(run.worker.done() for run in expired))
        assert sorted(entered[len(busy) :]) == sorted(run.id for run in expired)
        assert all(run.result.message == "만료" for run in expired)
        await asyncio.gather(*(run.cancel() for run in busy[1:]))

    asyncio.run(scenario())
    assert model.ainvoke.await_count == 6 and not bank.sent


def test_restart_respects_capacity_and_preserves_pending_approval(reopen, monkeypatch, bank):
    total = runs.MAX_ACTIVE + 2
    model = script([call(amount=3)], *(["완료"] * total))
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            pending = start(storage)
            await pending.worker
            await pending.suspend()
            for _ in range(total):
                await start(storage).suspend()  # 첫 실행 직전 종료

        async with reopen() as storage:
            entered = []
            release = asyncio.Event()
            execute = runs.Run._execute

            async def hold(run):
                entered.append(run.id)
                await release.wait()
                await execute(run)

            monkeypatch.setattr(runs.Run, "_execute", hold)
            restored = await runs.restore_runs(storage, None)
            waiting = restored.pop(pending.id)
            assert waiting.waiting and not waiting.active
            await until(lambda: len(entered) >= runs.MAX_ACTIVE)
            assert entered == list(restored)[: runs.MAX_ACTIVE]
            assert sum(run.active for run in restored.values()) == runs.MAX_ACTIVE
            release.set()
            await until(lambda: all(run.worker.done() for run in restored.values()))
            assert entered == list(restored)
            assert all(run.result.message == "완료" for run in restored.values())
            await waiting.cancel()
            assert not await runs.restore_runs(storage, None)

    asyncio.run(scenario())
    assert not bank.sent


def test_cancel_queued_restore_and_reuse_slots_after_failure(monkeypatch):
    async def scenario():
        storage = checkpoint.memory_storage()
        for _ in range(runs.MAX_ACTIVE + 2):
            await start(storage).suspend()
        entered = []
        execute = runs.Run._execute

        async def hold(run):
            entered.append(run.id)
            if len(entered) <= runs.MAX_ACTIVE:
                await asyncio.Future()
            await execute(run)

        monkeypatch.setattr(runs.Run, "_execute", hold)
        monkeypatch.setattr(runs, "build_model", Mock(side_effect=RuntimeError))
        restored = list((await runs.restore_runs(storage, None)).values())
        await until(lambda: len(entered) >= runs.MAX_ACTIVE)
        queued, last = restored[runs.MAX_ACTIVE :]
        await queued.cancel()
        assert queued.result.status == TaskStatus.CANCELLED and not last.active
        await restored[0].cancel()
        await until(lambda: last.worker.done())
        assert last.result.status == TaskStatus.FAILED
        assert entered == [run.id for run in restored if run is not queued]
        await asyncio.gather(*(run.cancel() for run in restored[1 : runs.MAX_ACTIVE]))

        batch = [start(storage) for _ in range(runs.MAX_ACTIVE)]
        assert all(run.active for run in batch)
        await asyncio.gather(*(run.cancel() for run in batch))
        assert not await runs.restore_runs(storage, None)

    asyncio.run(scenario())
