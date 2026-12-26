"""추가 질문은 현재 실행의 정보만 보충하며 실제 작업을 승인하지 않는다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import (
    ApprovalStatus,
    ClarificationAnswer,
    ClarificationPreview,
    Scope,
    TaskStatus,
)
from app.runtime import checkpoint, clarification, runs

from .test_approval import Bank, call, script, start, until, use
from .test_approval import reopen as reopen


def question(id="q1", options=None):
    return call("ask_user", id, question="어느 항목인가요?", options=options or [])


@pytest.mark.parametrize(
    "kind,labels",
    [
        ("single_choice", []),
        ("single_choice", ["하나"]),
        ("single_choice", ["A", " A "]),
        ("text", ["A", "B"]),
    ],
)
def test_invalid_options(kind, labels):
    with pytest.raises(ValidationError):
        ClarificationPreview(
            title="선택",
            kind=kind,
            options=[{"id": str(i), "label": label} for i, label in enumerate(labels)],
        )


@pytest.mark.parametrize("day", ["월요일", "화요일"], ids=["monday", "tuesday"])
@pytest.mark.parametrize("direct", [False, True], ids=["choice", "text"])
def test_schedule_looks_up_only_the_answered_day_once(day, direct):
    async def scenario():
        message = "요일을 직접 입력해서 일정 알려줘" if direct else "일정 알려줘"
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        run = runs.Run(message, "mock", scope)
        await run.worker
        question = run.pending_question
        assert question is not None and not run.lookups
        if direct:
            answer = ClarificationAnswer(question_id=question.question_id, text=day)
        else:
            choice = next(option for option in question.preview.options if option.label == day)
            answer = ClarificationAnswer(question_id=question.question_id, option_id=choice.id)
        assert await run.submit_answer(answer)
        await run.worker
        assert run.result.status == TaskStatus.COMPLETED and day in run.result.message
        assert [lookup.input for lookup in run.lookups] == [{"day": day}]
        assert run.summary.tool_calls == 1

    asyncio.run(scenario())


def test_resume_after_restore_defers_other_calls_and_requires_approval(reopen, monkeypatch):
    bank = Bank()
    model = script(
        [call(amount=10), question(options=["가상 항목 A", "가상 항목 B"])],
        [call("pay", "p2", amount=20)],
        "완료",
    )
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            before = datetime.now(UTC)
            run = start(storage)
            await run.worker
            first = run.view()
            issued = first.clarification.expires_at - timedelta(minutes=30)
            assert before <= issued <= datetime.now(UTC)
            assert first.status == TaskStatus.WAITING_CLARIFICATION
            assert first.progress_preview.stage == "waiting_clarification"
            assert not run.active and first.approval is None and not bank.sent
            assert not run.decide(ApprovalStatus.APPROVED)
            assert first.clarification.preview.kind == "single_choice"
            qid = first.clarification.question_id
            payload = json.loads(run.events[-1].split("data: ")[1])
            assert payload == {"run_id": str(run.id), "question_id": str(qid)}
            await run.suspend()
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.view() == first and not restored.active
            assert model.ainvoke.await_count == 1
            answer = ClarificationAnswer(question_id=qid, option_id="opt_2")
            before = datetime.now(UTC)
            assert await restored.submit_answer(answer)
            assert not await restored.submit_answer(answer)
            await restored.worker
            assert restored.view().status == TaskStatus.WAITING_APPROVAL and not bank.sent
            assert restored.view().clarification is None
            issued = restored.approval.expires_at - timedelta(minutes=30)
            assert before <= issued <= datetime.now(UTC)
            prompts = model.ainvoke.await_args.args[0]
            assert json.loads(prompts[-1].text) == {"answer": "가상 항목 B"}
            assert prompts[-2].tool_call_id == "p1"
            assert not await restored.submit_answer(answer)
            assert restored.decide(ApprovalStatus.APPROVED)
            await restored.worker
            assert restored.view().task_id == first.task_id
            assert restored.result.status == TaskStatus.COMPLETED
            assert [a.arguments["amount"] for a in bank.sent] == [20]
            assert restored.summary.tool_calls == 1
            assert all("어느 항목" not in e and "가상 항목" not in e for e in restored.events)
            assert run.id not in await runs.restore_runs(storage, None)

    asyncio.run(scenario())


def test_text_is_one_use_and_question_count_is_bounded(monkeypatch):
    model = script(*[[question(f"q{i}")] for i in range(4)])
    use(monkeypatch, model)

    async def scenario():
        run = start(checkpoint.memory_storage())
        await run.worker
        previous = None
        for _ in range(3):
            pending = run.pending_question
            assert pending.preview.kind == "text"
            if previous:
                assert previous.question_id != pending.question_id
                assert not await run.submit_answer(previous)
            previous = ClarificationAnswer(question_id=pending.question_id, text="  가상 답변  ")
            assert await run.submit_answer(previous)
            await run.worker
            assert json.loads(model.ainvoke.await_args.args[0][-1].text) == {"answer": "가상 답변"}
        assert run.result.status == TaskStatus.FAILED and "질문 한도" in run.result.message
        assert "가상 답변" not in str(run.events)
        assert run.view().clarification is None

    asyncio.run(scenario())


@pytest.mark.parametrize("expire", [False, True])
def test_cancel_and_expiry_never_invoke_model_again(monkeypatch, expire):
    model = script([question()])
    use(monkeypatch, model)
    if expire:
        monkeypatch.setattr(clarification, "CLARIFICATION_TTL", timedelta(milliseconds=20))

    async def scenario():
        storage = checkpoint.memory_storage()
        run = start(storage)
        await run.worker
        if expire:
            await until(lambda: run.result)
            await run.worker
            assert run.clarification.status == "expired"
        else:
            await run.cancel()
            assert run.clarification.status == "cancelled"
        assert model.ainvoke.await_count == 1
        assert run.result.status == TaskStatus.CANCELLED and not run.active
        assert not await run.submit_answer(
            ClarificationAnswer(question_id=run.clarification.question_id, text="늦은 답")
        )
        assert run.id not in await runs.restore_runs(storage, None)

    asyncio.run(scenario())


def test_restart_after_accepting_answer_before_next_model_call(monkeypatch):
    model = script([question()], "재개됨")
    use(monkeypatch, model)

    async def scenario():
        storage = checkpoint.memory_storage()
        run = start(storage)
        await run.worker
        answer = ClarificationAnswer(question_id=run.pending_question.question_id, text="가상 답변")
        # 접수 직후, 다음 추론 전에 worker가 종료돼도 suspend가 추가 저장한 값에 기대지 않는다.
        monkeypatch.setattr(run, "_unsafe_checkpoint", asyncio.Event().wait)
        async with asyncio.timeout(3):
            accepted = await asyncio.gather(run.submit_answer(answer), run.submit_answer(answer))
        assert sorted(accepted) == [False, True]
        run.suspending = True
        await run._stop()
        restored = (await runs.restore_runs(storage, None))[run.id]
        await restored.worker
        assert restored.result.message == "재개됨"
        assert model.ainvoke.await_count == 2
        assert json.loads(model.ainvoke.await_args.args[0][-1].text) == {"answer": "가상 답변"}

    asyncio.run(scenario())
