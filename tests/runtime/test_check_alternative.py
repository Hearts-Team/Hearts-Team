"""승인 범위 밖의 대안은 별도 결정과 새 전화 한 건으로만 실행한다."""

import asyncio
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock

import pytest

from app.contracts import BookingViewState, TimeWindow, ToolOutcome
from app.contracts.booking import ApprovedCall, CallEvidence
from app.runtime import AgentRuntime, checkpoint, runs

from .check_fakes import CheckExample
from .run_helpers import call
from .test_check_acceptance import serve
from .test_check_execution import approve, enable_execution, prepare, start
from .test_proposal_checks import limits_for


@pytest.mark.parametrize(
    "case", ["direct", "reconfirm", "rejected", "expired", "followup_revoked", "limit"]
)
def test_outside_slot_needs_fresh_decision_before_redial_and_calendar(monkeypatch, case):
    restart = case == "reconfirm"
    if case == "limit":
        # 첫 제안에는 일정 도구 한 번이 남지만 대안 제안에서 그 한 번을 쓴다.
        monkeypatch.setattr(runs, "AgentRuntime", partial(AgentRuntime, max_tool_calls=4))
    scene = CheckExample()
    later = TimeWindow(start="2030-04-12T14:00:00+09:00", end="2030-04-12T14:30:00+09:00")
    slot = later.model_dump(mode="json")
    model = prepare(
        [call("propose_alternative", "offer", **slot)],
        [call("update_booking_calendar", "write", **slot)],
        "확인한 작업을 정리합니다.",
    )

    def report(action):
        first = ApprovedCall.model_validate(action.arguments) == scene.confirm
        return CallEvidence(
            operation_id=action.operation_id,
            dispatch="sent",
            report="final",
            report_ref="original" if first else "changed",
            report_version=1,
            target_match="same",
            effect="unchanged" if first else "rescheduled",
            answer="alternatives" if first else "answered",
            alternatives=(later.start,) if first else (),
            start=None if first else later.start,
            end=None if first else later.end,
            confirmed_at=None if first else scene.now(),
        )

    async def scenario():
        req = scene.confirm.requirements
        support = await scene.phone.assess(scene.scope, req)
        new_call = scene.confirm.model_copy(
            update={"requirements": req.model_copy(update={"windows": (later,)})}
        )
        scene.phone.register(new_call, support)
        execution = enable_execution(scene, report=report)
        storage = checkpoint.memory_storage()
        options = dict(execution=execution, limits=limits_for(scene))
        async with serve(monkeypatch, scene, model, storage, **options) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            first = run.approval
            await approve(client, run)
            if case == "limit":
                assert not run.waiting and (await client.get("/api/pending")).json() == []
                assert run.closed_check.status == "partial_failed"
                assert run.closed_check.booking_result.outcome == "ALTERNATIVE"
                assert run.closed_check.booking_result.alternatives == (later.start,)
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
                return
            assert run.waiting and run.approval
            assert {tool.name for tool in model.bind_tools.call_args.args[0]} == {
                "inspect_booking",
                "propose_alternative",
            }
            path = f"/api/runs/{run.id}"
            detail = await client.get(path)
            view = BookingViewState.model_validate(detail.json()["booking_state"])
            assert view.latest_decision.approval_id == first.approval_id
            assert view.current.reason == "alternative"
            assert view.current.approval.allowed_windows == (later,)
            assert view.current.allowed_options == ("confirm_within_limits",)
            assert view.current.approval.approval_id != first.approval_id
            second_id = run.approval.action.operation_id
            assert second_id != first.action.operation_id
            stale = view.latest_decision.model_dump(mode="json")
            assert (await client.post(path + "/decision", json=stale)).status_code == 409
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

            if case in ("rejected", "expired", "followup_revoked"):
                reject = {"approval_id": str(run.approval.approval_id), "approve": False}
                if case == "rejected":
                    commit = checks.ledger.commit_check_transition

                    async def lost_reply(*args):
                        await commit(*args)
                        raise TimeoutError

                    monkeypatch.setattr(checks.ledger, "commit_check_transition", lost_reply)
                    response = await client.post(path + "/decision", json=reject)
                    assert response.status_code == 200
                elif case == "followup_revoked":
                    scene.resources.revoked.add(scene.account.account_id)
                    assert (await client.get("/api/pending")).json() == []
                    result = (await client.get(path)).json()
                    assert "계정 연결과 권한" in result["message"]
                    assert result["booking_result"]["summary"] == result["message"]
                else:
                    scene.clock = run.approval.expires_at
                    await run.close_wait("expired")
                closed = (await checks.ledger.body(run.id))["closed_check"]
                assert closed["status"] == "partial_failed" and closed["reason"] == case
                assert closed["booking_result"]["outcome"] == "ALTERNATIVE"
                assert closed["booking_result"]["alternatives"] == [slot["start"]]
                assert (await client.post(path + "/decision", json=reject)).status_code == 409
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
                return

            if restart:
                # 대안 승인은 기록했지만 P2가 아직 발신에 진입하지 않은 시점에 중단한다.
                monkeypatch.setattr(run, "_approved_checkpoint", AsyncMock())
            await approve(client, run)

        if restart:
            before = run.check.execution
            assert not before.phone.entered_at
            scene.clock += timedelta(seconds=10)
            async with serve(monkeypatch, scene, model, storage, **options) as (
                client,
                checks,
            ):
                run = checks.runs[run.id]
                await run.worker
                current = run.view(booking_v2=True).booking_state.current
                assert current and current.reason == "reconfirm"
                assert current.approval.approval_id != view.current.approval.approval_id
                assert current.approval.expires_at == view.current.approval.expires_at
                assert current.approval.allowed_windows == (later,)
                assert run.approval.action == before.phone.action
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
                await approve(client, run)
                after = run.closed_check.execution
                assert after.grant.phone == before.grant.phone
                assert after.grant.calendar == before.grant.calendar
                assert not after.history[-1].phone.entered_at

        result = run.closed_check.execution
        assert len(result.history) == (2 if restart else 1)
        previous = result.history[0]
        assert previous.phone.evidence.operation_id == first.action.operation_id
        assert previous.phone.evidence.effect == "unchanged"
        assert result.phone.evidence.operation_id == second_id
        assert result.phone.evidence.effect == "rescheduled"
        assert result.finished and result.calendar.outcome == ToolOutcome.SUCCEEDED
        assert scene.phone.dial_count == 2 and scene.resources.update_calls == 1
        event = scene.resources.events[scene.account.account_id, scene.target.refs.event_id]
        assert event.window == later

    asyncio.run(asyncio.wait_for(scenario(), 10))
