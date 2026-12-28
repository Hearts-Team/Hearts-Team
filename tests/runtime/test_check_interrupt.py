"""확인 중단이 최초 제안 한 건에만 대응하는지 실제 그래프와 대조한다."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import ToolMessage

from app.contracts import ApprovalStatus, ClarificationAnswer, Context, Memory, TaskStatus
from app.contracts.interfaces import ActionConflict, ToolSpec
from app.runtime import AgentRuntime, checkpoint
from app.runtime.check_execution import update_booking_calendar
from app.runtime.check_interrupt import (
    CheckDiscard,
    CheckReply,
    discard_consumed,
    read_interrupt,
    reply_consumed,
)
from app.runtime.check_selection import CheckSelection

from .check_fakes import CheckExample
from .run_helpers import Bank, call, look, script
from .test_proposal_checks import proposal, tools_for


def test_approval_interrupt_only_matches_first_unanswered_proposal():
    scene = CheckExample()
    model = script(
        [call("inspect_booking", "target"), call("check_availability", "times")],
        [
            proposal("inquire_only"),
            call("propose_booking", "later", option="confirm_within_limits"),
        ],
    )

    async def scenario():
        selection, basis = CheckSelection(), scene.basis
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        agent = AgentRuntime(
            model,
            tools=await tools_for(scene, {}, selection=selection, accepted_basis=basis),
            checkpointer=checkpoint.memory_storage().saver,
            check_selection=selection,
            check_now=scene.now,
            allow_clarification=True,
        )
        result = await agent.run(scene.task, run_id=scene.run_id)
        assert result.status == TaskStatus.WAITING_APPROVAL
        snapshot = await agent.graph.aget_state(agent._thread(scene.run_id))
        stop = await agent.pending_check(scene.run_id)
        assert stop.interrupt_id == snapshot.interrupts[0].id and stop.call_id == "proposal"
        assert stop.candidate.view.allowed_options == ("inquire_only",)

        # ID가 달라졌거나 보류 응답이 유실되면 요청을 추측해 복구하지 않는다.
        state = snapshot.values
        for invalid in (
            snapshot._replace(next=("execute",)),
            snapshot._replace(interrupts=()),
            snapshot._replace(values=dict(state, check_call_id="later")),
            snapshot._replace(values=dict(state, messages=state["messages"][:-1])),
            snapshot._replace(values=dict(state, check_candidate=None)),
            snapshot._replace(values=dict(state, authorized_request_ref="unexpected")),
        ):
            with pytest.raises(ValueError):
                read_interrupt(invalid, scene.run_id)
        with pytest.raises(ValueError):
            read_interrupt(snapshot, uuid4())
        assert model.ainvoke.await_count == 2
        scene.assert_read_only()

    asyncio.run(scenario())


def test_approved_interrupt_rejects_mixed_authority_and_does_not_redial_after_question():
    scene, storage = CheckExample(), checkpoint.memory_storage()
    model = script(
        [call("inspect_booking", "target"), call("check_availability", "times")],
        [proposal()],
        [call("ask_user", "question", question="추가로 확인할 정보가 있나요?")],
        "확인했습니다.",
    )

    def agent(selection, execution=None, tools=(), *, questions=True):
        return AgentRuntime(
            model,
            tools=tools,
            checkpointer=storage.saver,
            check_selection=selection,
            check_execution=execution,
            check_now=scene.now,
            allow_clarification=questions,
        )

    async def scenario():
        selection, basis = CheckSelection(), scene.basis
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        tools = await tools_for(scene, {}, selection=selection, accepted_basis=basis)
        # 일반 조회·변경, 단계가 다른 도구, 승인 표시를 뺀 제안은 모델 연결 전 거절한다.
        for bad in (
            ToolSpec(tool=look, needs_approval=False),
            Bank().spec(),
            ToolSpec(tool=update_booking_calendar, needs_approval=True),
            ToolSpec(tool=next(s.tool for s in tools if s.needs_approval), needs_approval=False),
        ):
            with pytest.raises(ValueError, match="현재 단계"):
                agent(selection, tools=[bad])
        model.bind_tools.assert_not_called()
        initial = agent(selection, tools=tools)
        await initial.run(scene.task, run_id=scene.run_id)
        stop = await initial.pending_check(scene.run_id)
        decision = stop.approval.model_copy(update={"status": ApprovalStatus.APPROVED})
        execution = SimpleNamespace(
            decision=decision,
            candidate=stop.candidate,
            interrupt_id="stale",
            call_id=stop.call_id,
            execute_one=AsyncMock(
                return_value=ToolMessage(
                    "확인할 정보가 더 필요합니다.",
                    name="propose_booking",
                    tool_call_id=stop.call_id,
                )
            ),
        )
        with pytest.raises(ValueError, match="현재 단계"):
            agent(stop.selection, execution, tools=tools)
        approved = agent(stop.selection, execution)
        with pytest.raises(ActionConflict):
            await approved.run(scene.task, run_id=scene.run_id, decision=decision)
        execution.execute_one.assert_not_awaited()
        execution.interrupt_id = stop.interrupt_id
        result = await approved.run(scene.task, run_id=scene.run_id, decision=decision)
        assert result.status == TaskStatus.WAITING_CLARIFICATION
        question = await approved.pending_check(scene.run_id)
        assert stop.selection.candidate_id and question.selection.candidate_id is None
        (ready,) = [
            item
            async for item in approved.graph.aget_state_history(approved._thread(scene.run_id))
            if item.next == ("execute",)
        ]
        for mixed in ({"authorized_request_ref": "other"}, {"approval": None}):
            with pytest.raises(ActionConflict):
                await approved._execute_check({**ready.values, **mixed}, None)
        answer = ClarificationAnswer(
            question_id=question.clarification.question_id, text="개인 답변 원문"
        )
        reply = CheckReply(
            question.interrupt_id,
            question.call_id,
            question.clarification.model_copy(update={"status": "answered"}),
        )
        # 새 질문을 막는 서버도 이전 버전에서 이미 열어 둔 질문은 재개한다.
        resumed = agent(question.selection.answered(answer), execution, questions=False)
        result = await resumed.run(
            scene.task, run_id=scene.run_id, clarification_answer=answer, check_reply=reply
        )
        assert result.status == TaskStatus.COMPLETED
        assert answer.text not in str(model.ainvoke.await_args.args[0])
        execution.execute_one.assert_awaited_once()
        assert execution.execute_one.await_args.args[1:] == (decision, None)
        scene.assert_read_only()

    asyncio.run(scenario())


def test_answer_only_resumes_its_interrupt_and_survives_graph_progress():
    scene = CheckExample()
    model = script(
        [call("ask_user", "first", question="첫 질문")],
        [call("ask_user", "second", question="두 번째 질문")],
    )
    storage = checkpoint.memory_storage()

    def answered(snapshot):
        stop = read_interrupt(snapshot, scene.run_id)
        question = stop.clarification.model_copy(update={"status": "answered"})
        answer = ClarificationAnswer(question_id=question.question_id, text="비공개 입력")
        reply = CheckReply(stop.interrupt_id, stop.call_id, question)
        return answer, stop.selection.answered(answer), reply

    async def ask(selection, **kwargs):
        agent = AgentRuntime(
            model,
            tools=await tools_for(scene, {}, selection=selection, accepted_basis=scene.basis),
            answer_rules=lambda: "일반 대화 지침",
            checkpointer=storage.saver,
            check_selection=selection,
            check_now=scene.now,
            allow_clarification=True,
        )
        context = Context(scope=scene.scope, memories=[Memory(text="개인 기억", source="대화")])
        result = await agent.run(scene.task, run_id=scene.run_id, context=context, **kwargs)
        assert result.status == TaskStatus.WAITING_CLARIFICATION
        return agent

    async def scenario():
        basis = scene.basis
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        agent = await ask(CheckSelection())
        thread = agent._thread(scene.run_id)
        first = await agent.graph.aget_state(thread)
        answer, selection, reply = answered(first)
        assert not reply_consumed(first, scene.run_id, answer, selection, reply)
        with pytest.raises(ValueError):
            reply_consumed(first._replace(interrupts=()), scene.run_id, answer, selection, reply)
        for changed in (replace(reply, interrupt_id="other"), replace(reply, call_id="other")):
            with pytest.raises(ValueError):
                await ask(selection.model_copy(), clarification_answer=answer, check_reply=changed)
        assert model.ainvoke.await_count == 1

        # 실행 행에는 첫 답변이 남고 그래프만 다음 판단 또는 두 번째 중단까지 저장된 경우.
        agent = await ask(selection.model_copy(), clarification_answer=answer, check_reply=reply)
        messages = str(model.ainvoke.await_args_list)
        for hidden in (answer.text, "개인 기억", "일반 대화 지침"):
            assert hidden not in messages
        second = await agent.graph.aget_state(thread)
        progress = [
            s
            async for s in agent.graph.aget_state_history(thread)
            if s.next == ("reason",) and s.values.get("check_reply")
        ]
        (resumed,) = progress
        for snapshot in (resumed, second):
            assert reply_consumed(snapshot, scene.run_id, answer, selection, reply)
            assert answer.text not in str(snapshot.values)
            missing = snapshot._replace(values=dict(snapshot.values, check_reply=None))
            with pytest.raises(ValueError):
                reply_consumed(missing, scene.run_id, answer, selection, reply)
        with pytest.raises(ValueError):
            reply_consumed(first, scene.run_id, *answered(second))
        assert model.ainvoke.await_count == 2
        scene.assert_read_only()

    asyncio.run(scenario())


def test_discard_yields_one_nonexecution_and_requires_new_evidence():
    scene = CheckExample()
    storage, recorded = checkpoint.memory_storage(), {}
    model = script(
        [call("inspect_booking", "first"), call("check_availability", "times")],
        [proposal()],
        [call("propose_booking", "too_early", option="inquire_only")],
        [call("ask_user", "question", question="문의할 조건이 더 있나요?")],
        [call("inspect_booking", "again"), call("check_availability", "times_again")],
        [call("propose_booking", "changed", option="inquire_only")],
    )

    async def start(selection, version, **kwargs):
        agent = AgentRuntime(
            model,
            tools=await tools_for(scene, recorded, selection=selection, accepted_basis=scene.basis),
            checkpointer=storage.saver,
            check_selection=selection,
            check_now=scene.now,
            check_view_version=version,
            allow_clarification=True,
        )
        await agent.run(scene.task, run_id=scene.run_id, **kwargs)
        return agent, await agent.graph.aget_state(agent._thread(scene.run_id))

    async def scenario():
        basis, run_id = scene.basis, scene.run_id
        await scene.proposals.hold(
            scene.scope, basis.proposal.proposal_id, basis.problem_ref, "accepted"
        )
        _, first = await start(CheckSelection(), 2)
        stop = read_interrupt(first, run_id)
        discard = CheckDiscard(stop.approval.approval_id, stop.interrupt_id, stop.call_id, uuid4())
        selection = stop.selection.model_copy(update={"candidate_id": None, "target_key": None})
        assert not discard_consumed(first, run_id, discard)
        for changed in (replace(discard, approval_id=uuid4()), replace(discard, call_id="later")):
            with pytest.raises(ValueError):
                await start(selection.model_copy(), 4, check_discard=changed)
        assert model.ainvoke.await_count == 2

        agent, asking = await start(selection.model_copy(), 4, check_discard=discard)
        question = read_interrupt(asking, run_id)
        assert question.clarification and len(recorded) == 1
        (resumed,) = [
            s
            async for s in agent.graph.aget_state_history(agent._thread(run_id))
            if s.next == ("reason",)
            and s.values.get("check_discard")
            and not s.values.get("requested")
            and s.values["messages"][-1] == discard.response()
        ]
        assert discard_consumed(resumed, run_id, discard)
        assert not resumed.values.get("approval") and not resumed.values.get("check_candidate")
        with pytest.raises(ValueError):
            discard_consumed(asking, run_id, replace(discard, transition_id=uuid4()))
        messages = resumed.values["messages"]
        for invalid in (messages[:-1], messages + [discard.response()], messages[-1:]):
            with pytest.raises(ValueError):
                damaged = dict(resumed.values, messages=invalid)
                discard_consumed(resumed._replace(values=damaged), run_id, discard)

        answer = ClarificationAnswer(question_id=question.clarification.question_id, text="문의만")
        _, latest = await start(question.selection.answered(answer), 6, clarification_answer=answer)
        replacement = read_interrupt(latest, run_id)
        assert latest.values["messages"].count(discard.response()) == 1
        assert discard_consumed(latest, run_id, discard)
        assert replacement.approval.approval_id != discard.approval_id
        assert replacement.candidate.previous_approval_id == discard.approval_id
        assert replacement.candidate.operation_id != stop.candidate.operation_id
        assert replacement.candidate.matches(recorded[replacement.candidate.operation_id])
        assert replacement.candidate.view.reason == "changed"
        assert replacement.candidate.view.allowed_options == ("inquire_only",)
        assert model.ainvoke.await_count == 6
        scene.assert_read_only()

    asyncio.run(scenario())
