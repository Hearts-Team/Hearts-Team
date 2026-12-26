"""조회만 요청한 실행에서 외부 작업의 승인안을 만들지 않는다."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from langchain_core.messages import ToolMessage

from app.contracts import ClarificationAnswer, Scope, TaskStatus
from app.runtime import runs
from app.runtime.intent import read_only_goal

from .test_approval import Bank, call, script, use
from .test_approval import reopen as reopen
from .test_clarification import question


@pytest.mark.parametrize(
    "goal, expected",
    [
        ("도서관 전화번호랑 이용 시간을 알려줘", True),
        ("전화 걸지 말고 웹에서 확인만 해 주세요", True),
        ("‘전화해 주세요’라는 메일을 요약해 줘", True),
        ("전화해 달라는 안내문 내용 정리해줘", True),
        ("업체에 전화해서 확인하라는 공지 요약해 줘", True),
        ("전화로 알려 달라는 메일 내용을 확인해줘", True),
        ("예약해 둔 식당 주소를 찾아줘", True),
        ("Summarize this notice: Please call the store.", True),
        ("Call history summary", True),
        ("전화로 시간을 한 번 문의하고 통화 내용을 요약해 줘", False),
        ("일정 조회하고 3시로 변경해 줘", False),
        ("Look up the store and call them", False),
    ],
)
def test_goal_scope(goal, expected):
    assert read_only_goal(goal) is expected


def test_read_only_after_restore_keeps_lookup_and_refuses_action(reopen, monkeypatch):
    def unexpected(_):
        pytest.fail("조회만 요청했는데 승인 준비 또는 미리보기를 호출했습니다.")

    bank = Bank()
    model = script([question()], [call(amount=3), call("look", "l1")], "잔액 100원")
    use(monkeypatch, model, replace(bank.spec(), prepare=unexpected, preview=unexpected))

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
