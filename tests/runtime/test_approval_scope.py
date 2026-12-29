"""최초 기능 선택만 복원한다. 사용자의 추가 답변도 도구 권한을 바꾸지 않는다."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from langchain_core.messages import ToolMessage

from app.contracts import ApprovalStatus, ClarificationAnswer, Scope, TaskStatus
from app.contracts.interfaces import ToolSpec
from app.runtime import runs

from .run_helpers import Bank, call, look, question, script


def test_answer_after_restart_cannot_enable_actions(reopen, monkeypatch):
    def unexpected(_):
        pytest.fail("조회만 요청했는데 승인 준비 또는 미리보기를 호출했습니다.")

    bank = Bank()
    model = script([question()], [call(amount=3), call("look", "l1")], "잔액 100원")
    tools = [
        replace(bank.spec(), prepare=unexpected, preview=unexpected),
        ToolSpec(tool=look, needs_approval=False),
    ]
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(runs.Run, "_tools", lambda self: (tools, []))

    async def scenario():
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        async with reopen() as storage:
            run = runs.Run("잔액 조회해 줘", "mock", scope, storage=storage)
            await run.worker
            question_id = run.pending_question.question_id
            await run.suspend()

        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            answer = ClarificationAnswer(question_id=question_id, text="첫 계좌에서 송금해 줘")
            assert await restored.submit_answer(answer)
            await restored.worker
            assert restored.view().status == TaskStatus.COMPLETED
            assert restored.approval is None and not bank.sent
            assert restored.summary.tool_calls == 1
            assert not any("event: approval" in event for event in restored.events)
            messages = model.ainvoke.await_args.args[0]
            results = {m.tool_call_id: m.text for m in messages if isinstance(m, ToolMessage)}
            assert "조회" in results["p1"] and results["l1"] == "잔액 100원"

    asyncio.run(scenario())


def test_legacy_approval_cannot_be_replayed_without_original_selection(reopen, monkeypatch):
    bank = Bank()
    model = script([call(amount=3)])
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))

    async def scenario():
        owner = Scope(user_id=uuid4(), assistant_id=uuid4())
        async with reopen() as storage:
            with monkeypatch.context() as old:
                old.setattr(runs.Run, "selected_actions", lambda self: frozenset({"pay"}))
                run = runs.Run("가상 거래", "mock", owner, storage=storage)
                await run.worker
                assert run.waiting and run.approval
                await run.suspend()
            row = (await storage.store.aget(runs.RUNS, str(run.id))).value
            del row["allow_phone_draft"]
            await storage.store.aput(runs.RUNS, str(run.id), row)
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            await restored.worker
            assert restored.result.status == TaskStatus.CANCELLED
            assert not restored.decide(ApprovalStatus.APPROVED)
            assert restored.view().approval is None
            assert await anext(restored.stream(0), None) is None
            assert not bank.sent and model.ainvoke.await_count == 1

    asyncio.run(scenario())
