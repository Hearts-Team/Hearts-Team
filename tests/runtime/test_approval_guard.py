"""승인 저장과 실제 변경 사이의 시각·규격 변경. 외부 요청은 대역으로 센다."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Annotated

import pytest
from langchain_core.tools import InjectedToolArg, tool

from app.contracts import Action, ApprovalStatus, TaskStatus, ToolResult
from app.contracts.interfaces import ToolSpec
from app.runtime import checkpoint, graph, runs
from app.runtime.router import DecideRun, decide_run

from .run_helpers import Bank, call, script, start, tool_result, until, use


def at(monkeypatch, instant):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(graph, "datetime", Clock)
    monkeypatch.setattr(runs, "datetime", Clock)


@pytest.mark.parametrize("seconds", [-1, 0, 1])
def test_delay_after_approval_save(monkeypatch, seconds):
    bank = Bank()
    model = script([call(amount=3)], "완료")
    use(monkeypatch, model, replace(bank.spec(), revise=lambda args, edits: args | edits))

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        draft = job.approval
        release = asyncio.Event()

        async def pause():
            await release.wait()

        monkeypatch.setattr(job, "_unsafe_checkpoint", pause)
        response = await decide_run(
            DecideRun(approval_id=draft.approval_id, approve=True, edits={"memo": "최종"}), job
        )
        assert response.approval.action.arguments["memo"] == "최종" and not bank.sent
        at(monkeypatch, draft.expires_at + timedelta(seconds=seconds))
        release.set()
        await job.worker
        if seconds < 0:
            assert bank.sent == [response.approval.action]
            assert job.result.status == TaskStatus.COMPLETED
        else:
            assert not bank.sent and model.ainvoke.await_count == 1
            assert job.result.status == TaskStatus.FAILED and "기한" in job.result.message

    asyncio.run(scenario())


def test_version_changed_while_waiting_for_user(reopen, monkeypatch):
    bank = Bank()
    model = script([call(amount=2)])
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            job = start(storage)
            await job.worker
            await job.suspend()
        use(monkeypatch, model, replace(bank.spec(), approval_version=2))
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[job.id]
            assert restored.decide(ApprovalStatus.APPROVED)
            await restored.worker
            assert restored.result.status == TaskStatus.FAILED
            assert "규격" in restored.result.message and not bank.sent

    asyncio.run(scenario())


def test_restored_decision_after_deadline_does_not_offer_a_new_send(reopen, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=2)]), bank.spec())

    async def scenario():
        async with reopen() as storage:
            job = start(storage)
            await job.worker
            deadline = job.approval.expires_at
            saved = asyncio.Event()

            async def pause():
                saved.set()
                await asyncio.Future()

            monkeypatch.setattr(job, "_unsafe_checkpoint", pause)
            assert job.decide(ApprovalStatus.APPROVED)
            await until(saved.is_set)
            await job.suspend()
        at(monkeypatch, deadline)
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[job.id]
            await restored.worker
            assert not restored.waiting and not bank.sent
            assert restored.result.status == TaskStatus.FAILED and "기한" in restored.result.message

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["succeeded", "unknown"])
def test_expiry_and_version_change_do_not_block_lookup_of_sent_action(reopen, monkeypatch, outcome):
    bank = Bank()
    bank.block = True
    model = script([call(amount=2)], "완료")
    checked = []

    async def check(action):
        checked.append(action)
        return ToolResult(operation_id=action.operation_id, outcome=outcome)

    spec = replace(bank.spec(), recover=check)
    use(monkeypatch, model, spec)

    async def scenario():
        async with reopen() as storage:
            job = start(storage)
            await job.worker
            assert job.decide(ApprovalStatus.APPROVED)
            await until(lambda: bank.sent)
            await job.suspend()
        at(monkeypatch, job.approval.expires_at + timedelta(seconds=1))
        use(monkeypatch, model, replace(spec, approval_version=2))
        async with reopen() as storage:
            resumed = (await runs.restore_runs(storage, None))[job.id]
            await resumed.worker
            assert resumed.result.status == TaskStatus.COMPLETED
            assert checked == bank.sent == [job.approval.action]
            assert tool_result(model)["outcome"] == outcome

    asyncio.run(scenario())


def test_recheck_after_waiting_for_unknown_result(monkeypatch):
    bank = Bank()
    bank.error = TimeoutError()
    model = script([call(amount=2)], "미확인")
    checks = []

    async def scenario():
        async def check(action):
            checks.append(action)
            if len(checks) == 2:
                at(monkeypatch, deadline)
            return ToolResult(operation_id=action.operation_id, outcome="unknown")

        use(monkeypatch, model, replace(bank.spec(), recover=check))
        job = start(checkpoint.memory_storage())
        await job.worker
        deadline = job.approval.expires_at
        at(monkeypatch, deadline - timedelta(seconds=60))
        job.decide(ApprovalStatus.APPROVED)
        await job.worker
        assert job.approval.recovery_reason == "unknown_outcome"
        assert job.approval.expires_at == deadline
        job.decide(ApprovalStatus.APPROVED)
        await job.worker
        assert len(checks) == 2 and len(bank.sent) == 1
        assert tool_result(model)["outcome"] == "unknown"

    asyncio.run(scenario())


def test_mismatched_revision_stops_before_send(monkeypatch):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, bank.spec())

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        approval = job.approval
        changed = approval.action.model_copy(update={"expected_revision": "other"})
        job.approval = approval.model_copy(update={"action": changed})
        job.decide(ApprovalStatus.APPROVED)
        await job.worker
        assert not bank.sent and job.result.status == TaskStatus.FAILED

    asyncio.run(scenario())


@pytest.mark.parametrize("revision", [2, "2"])
def test_server_evidence_is_checked_against_execution_schema(monkeypatch, revision):
    sent = []

    @tool
    async def save(
        value: str,
        *,
        revision: Annotated[int, InjectedToolArg],
        action: Annotated[Action, InjectedToolArg],
    ) -> ToolResult:
        """서버에서 확인한 버전에 값을 저장한다."""
        sent.append((value, revision, action))
        return ToolResult(operation_id=action.operation_id, outcome="succeeded")

    model = script([call("save", value="승인", revision=99)], "완료")
    spec = ToolSpec(
        tool=save, needs_approval=True, prepare=lambda args: {**args, "revision": revision}
    )
    use(monkeypatch, model, spec)

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        action = job.approval.action
        assert action.arguments == {"value": "승인", "revision": revision}
        assert job.decide(ApprovalStatus.APPROVED)
        await job.worker
        if revision == 2:
            assert sent == [("승인", 2, action)]
            assert job.result.status == TaskStatus.COMPLETED
        else:
            assert not sent and job.result.status == TaskStatus.FAILED

    asyncio.run(scenario())


def test_edited_inputs_must_still_match_the_tool_schema(monkeypatch):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, replace(bank.spec(), revise=lambda args, edits: args | edits))

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        # 문자열 "4"를 4로 변환해 승인한 값과 다른 타입을 보내지 않는다.
        job.decide(ApprovalStatus.APPROVED, {"amount": "4"})
        await job.worker
        assert not bank.sent and job.result.status == TaskStatus.FAILED

    asyncio.run(scenario())


def test_changes_outside_edits_are_rejected_even_without_preview(monkeypatch):
    bank = Bank()
    model = script([call(amount=1)], "완료")
    spec = replace(bank.spec(), revise=lambda args, edits: args | edits | {"amount": True})
    use(monkeypatch, model, spec)

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        with pytest.raises(ValueError):
            job.decide(ApprovalStatus.APPROVED, {"memo": "수정"})
        assert job.waiting and not bank.sent
        job.decide(ApprovalStatus.REJECTED)
        await job.worker

    asyncio.run(scenario())


def test_legacy_proposal_without_tool_version_cannot_authorize_new_write(monkeypatch):
    model = script([call(amount=3)])
    bank = Bank()
    use(monkeypatch, model, bank.spec())
    propose = graph.AgentRuntime._propose

    async def legacy(self, state, runtime):
        proposal = await propose(self, state, runtime)
        proposal.pop("approval_contract")
        return proposal

    monkeypatch.setattr(graph.AgentRuntime, "_propose", legacy)

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        assert job.decide(ApprovalStatus.APPROVED)
        await job.worker
        assert not bank.sent and job.result.status == TaskStatus.FAILED
        assert "규격" in job.result.message

    asyncio.run(scenario())


def test_changed_final_arguments_in_execution_node_never_sent(monkeypatch):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, replace(bank.spec(), revise=lambda args, edits: args | edits))
    approve = graph.AgentRuntime._approve

    async def wrong_checkpoint(state):
        confirmed = await approve(state)
        confirmed["approval"]["action"]["arguments"]["memo"] = "다른 값"
        return confirmed

    monkeypatch.setattr(graph.AgentRuntime, "_approve", staticmethod(wrong_checkpoint))

    async def scenario():
        job = start(checkpoint.memory_storage())
        await job.worker
        assert job.decide(ApprovalStatus.APPROVED, {"memo": "승인한 값"})
        await job.worker
        assert job.result.status == TaskStatus.FAILED and not bank.sent
        assert "다른 값" not in job.result.message
        assert job.trace.approved is None

    asyncio.run(scenario())
