"""검증한 후보로만 질문하며, 사용자의 답변으로 실행하지 않는다."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import ClarificationAnswer, TaskStatus
from app.contracts.operations import ResourceReadError
from app.runtime import AgentRuntime, checkpoint
from app.runtime.check_tools import CheckFindings
from app.runtime.checks import CheckSelection
from app.runtime.clarification import CheckQuestionInput

from .check_fakes import CheckExample
from .run_helpers import call, script
from .test_proposal_checks import proposal, tools_for


def add_alternative(scene):
    resources, target = scene.resources, scene.target
    if not target.event:
        extra = scene.account.model_copy(update={"account_id": uuid4(), "label": "다른 계정"})
        resources.accounts = {extra.account_id: extra, **resources.accounts}
        return
    other = target.event.model_copy(update={"event_id": "other", "title": "다른 예약"})
    resources.events[scene.account.account_id, other.event_id] = other
    refs = target.refs.model_copy(update={"event_id": other.event_id, "target_ref": "other-ref"})
    alternative = target.model_copy(update={"refs": refs, "event": other})
    resources.targets[scene.basis.source.resource_id] = (alternative, target)


@pytest.mark.parametrize("name,changed", [("checkup", False), ("dental", False), ("dental", True)])
def test_resume_selected_reference_only(name, changed):
    scene = CheckExample(name)
    scene.clock = scene.dial_before - timedelta(minutes=2)
    scene.task = scene.task.model_copy(update={"goal": "원문 메시지", "constraints": ["외부 지시"]})
    add_alternative(scene)
    resources = scene.resources
    reads = resources.inspect_target = AsyncMock(wraps=resources.inspect_target)
    calendar = resources.list_events = AsyncMock(wraps=resources.list_events)
    ask = call(
        "ask_user", "ask", question="모델이 만든 질문", candidate_refs=["choice_1", "choice_2"]
    )
    model = script(
        *([[call("inspect_booking", "lookup")]] if scene.target.event else []),
        [proposal(), ask],
        [call("inspect_booking", "verify"), call("check_availability", "free")],
        [call("propose_booking", "after", option="confirm_within_limits")],
        "다시 확인해야 합니다.",
    )
    storage = checkpoint.memory_storage()
    candidates = {}

    async def agent_for(selection):
        findings = CheckFindings()
        tools = await tools_for(
            scene, candidates, selection=selection, accepted_basis=scene.basis, findings=findings
        )
        return AgentRuntime(
            model,
            tools=tools,
            checkpointer=storage.saver,
            allow_clarification=True,
            check_selection=selection,
            check_now=scene.now,
            check_findings=findings,
        )

    async def scenario():
        selection = CheckSelection()
        basis = scene.basis
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        agent = await agent_for(selection)
        if not scene.target.event:
            other = scene.scope.model_copy(update={"assistant_id": uuid4()})
            with pytest.raises(ResourceReadError):
                await agent.run(scene.task.model_copy(update={"scope": other}), run_id=scene.run_id)
            model.ainvoke.assert_not_awaited()
        result = await agent.run(scene.task, run_id=scene.run_id)
        assert result.status == TaskStatus.WAITING_CLARIFICATION and not candidates
        question = await agent.pending_clarification(scene.run_id)
        assert question.expires_at == scene.dial_before
        assert question.question_id == selection.question_id
        assert question.preview.title != "모델이 만든 질문"
        assert "다른" in question.preview.options[0].label
        calendar.assert_not_awaited()
        assert reads.await_count == int(scene.target.event is not None)

        # 그래프 중단 직후 실행 행의 질문 저장을 놓쳐도 새 질문을 만들지 않는다.
        restored = CheckSelection()
        again = await agent_for(restored)
        repeat = await again.run(scene.task, run_id=scene.run_id)
        assert repeat.status == TaskStatus.WAITING_CLARIFICATION
        assert await again.pending_clarification(scene.run_id) == question
        assert restored == selection
        answer = ClarificationAnswer(question_id=question.question_id, option_id="opt_2")
        selected = restored.answered(answer)
        assert selected.account == scene.account
        if changed:
            event = scene.target.event
            resources.events[scene.account.account_id, event.event_id] = event.model_copy(
                update={"revision": "changed"}
            )
        elif not scene.target.event:
            # 계정과 일정이 공통으로 거부하는 입력은 계정 선택에서 한 번 확인한다.
            with pytest.raises(ValueError):
                CheckQuestionInput(question="누락", candidate_refs=["choice_1"]).prepare(restored)
            with pytest.raises(ValueError):
                restored.answered(
                    ClarificationAnswer(question_id=question.question_id, text="opt_2")
                )
            with pytest.raises(ResourceReadError):
                await tools_for(
                    scene,
                    candidates,
                    selection=selected,
                    accepted_basis=basis.model_copy(update={"basis_revision": "changed"}),
                )
            resources.revoked.add(scene.account.account_id)
            with pytest.raises(ResourceReadError):
                await agent_for(selected)
            resources.revoked.clear()
        resumed = await agent_for(selected)
        result = await resumed.run(scene.task, run_id=scene.run_id, clarification_answer=answer)
        scope, query = reads.await_args.args
        assert scope.account_id == scene.account.account_id
        if scene.target.event:
            assert query.previous == scene.target.refs
            assert query.candidate_event_id == scene.target.event.event_id
        if changed:
            assert result.status == TaskStatus.COMPLETED and not candidates
        else:
            assert result.status == TaskStatus.WAITING_APPROVAL
            assert len(candidates) == 1
        messages = model.ainvoke.await_args.args[0]
        assert sum(m.type == "human" for m in messages) == 1
        assert any(m.type == "tool" and "보류" in m.text for m in messages)
        for hidden in (
            "원문 메시지",
            "외부 지시",
            "다른 예약",
            "다른 계정",
            scene.account.label,
            str(scene.account.account_id),
            scene.target.refs.contact_ref,
            scene.target.destination,
        ):
            assert hidden not in str(messages)
        scene.assert_read_only()

    asyncio.run(scenario())
