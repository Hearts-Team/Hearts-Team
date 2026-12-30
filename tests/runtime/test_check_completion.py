"""약속은 선택한 항목에서만 만들고 미확인 작업은 모델로 재시도하지 않는다."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage

from app.contracts import ApprovalStatus, BookingDecision
from app.runtime import AgentRuntime, checkpoint
from app.runtime.check_selection import CheckSelection
from app.runtime.grants import review_grant, select_option

from .check_fakes import CheckExample
from .run_helpers import call, script
from .test_proposal_checks import proposal, tools_for


@pytest.mark.parametrize("case", ["interrupted", "budget"])
def test_repair_enters_only_once_and_reserves_a_final_turn(case):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    model = script(
        [call("inspect_booking", "target"), call("check_availability", "times")],
        [proposal()],
        "일정 반영을 마쳤습니다.",
        "일정 반영을 마쳤습니다.",
    )

    def agent(selection, tools=(), execution=None):
        return AgentRuntime(
            model,
            tools=tools,
            checkpointer=storage.saver,
            check_selection=selection,
            check_now=scene.now,
            check_execution=execution,
            max_model_calls=4 if case == "budget" else 6,
        )

    async def scenario():
        selection, basis = CheckSelection(), scene.basis
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        initial = agent(
            selection, await tools_for(scene, {}, selection=selection, accepted_basis=basis)
        )
        await initial.run(scene.task, run_id=scene.run_id)
        stop = await initial.pending_check(scene.run_id)
        choice = BookingDecision(
            approval_id=stop.approval.approval_id, approve=True, option_id="confirm_within_limits"
        )
        grant = select_option(stop.candidate, choice, scene.now())

        async def review(*, can_repair):
            return review_grant(grant, version=8, confirmed=True, can_repair=can_repair)

        execution = SimpleNamespace(
            decision=stop.approval.model_copy(update={"status": ApprovalStatus.APPROVED}),
            candidate=stop.candidate,
            interrupt_id=stop.interrupt_id,
            call_id=stop.call_id,
            execute_one=AsyncMock(
                return_value=ToolMessage(
                    "예약을 변경했습니다.",
                    tool_call_id=stop.call_id,
                    name="propose_booking",
                )
            ),
            review_completion=review,
            enter_repair=AsyncMock(side_effect=[True, False]),
        )
        current = agent(stop.selection, execution=execution)
        if case == "interrupted":
            entered = asyncio.Event()
            replies = model.ainvoke.side_effect

            async def pause(*args, **kwargs):
                if model.ainvoke.await_count == 4:
                    entered.set()
                    await asyncio.Event().wait()
                return next(replies)

            model.ainvoke.side_effect = pause
            task = asyncio.create_task(current.run(scene.task, run_id=scene.run_id))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            current = agent(stop.selection, execution=execution)
        result = await current.run(scene.task, run_id=scene.run_id)
        snapshot = await current.graph.aget_state(current._thread(scene.run_id))
        assert not snapshot.next
        saved = snapshot.values["completion_review"]
        assert saved["unmet"] == ["calendar"] and not saved["repair"]
        assert saved["used"] == (case != "budget")
        assert model.ainvoke.await_count == (3 if case == "budget" else 4)
        if case == "interrupted":
            assert model.ainvoke.await_args.args[0][-1].text.endswith(
                (await review(can_repair=True)).hint
            )
        assert "일정 반영을 마쳤습니다." not in result.message
        execution.execute_one.assert_awaited_once()

    asyncio.run(scenario())
