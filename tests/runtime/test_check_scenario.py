"""실제 제안 저장소와 충돌 판정을 거쳐 전화·일정·알림 대역까지 한 실행으로 연결한다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.contracts.booking import CallEvidence
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey
from app.proactivity import reasoning
from app.runtime import check_execution, checkpoint
from app.runtime.check_delivery import CheckDelivery
from app.runtime.checks import ProposalNotRegistered
from app.runtime.runs import Run

from .check_fakes import CheckExample, Pause
from .check_helpers import assert_handoffs, scenario_options
from .run_helpers import call, script, until
from .test_check_acceptance import body, inputs_for, path, serve
from .test_check_end_recovery import closed_result
from .test_check_execution import SLOT, approve, prepare, start
from .test_proposal_checks import limits_for, proposal
from .test_proposal_source import engine as engine


@pytest.mark.parametrize("first_report", ["final", "pending", "before_close"])
def test_two_devices_share_one_approval_and_one_call(monkeypatch, engine, first_report):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    booking = CallEvidence.model_validate(scene.raw["report"])

    def final_report(action):
        return booking.model_copy(update={"operation_id": action.operation_id})

    options = scenario_options(
        engine, scene, report=final_report if first_report == "final" else lambda _: None
    )
    if first_report == "before_close":
        options["execution"] = replace(options["execution"], recheck_pending_before_close=True)
    service = options["delivery"].handoff
    service.supports_updates = True
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    conflict = scene.basis.conflict
    key = (conflict.account_id, conflict.event_id)
    meeting = scene.resources.events[key].model_copy(deep=True)
    target = scene.account.account_id, scene.target.refs.event_id
    original = scene.resources.events[target].model_copy(deep=True)
    find = Mock(wraps=reasoning.find)
    monkeypatch.setattr(reasoning, "find", find)
    publish = scene.phone.publish

    def late_report(action, evidence):
        # 확정 10:30:59, 마감 10:31, 보고 수신 10:32, 일정 반영 마감 10:40
        scene.clock = scene.dial_before + timedelta(minutes=1)
        publish(action, evidence)

    monkeypatch.setattr(scene.phone, "publish", late_report)
    invoke = AsyncMock(wraps=scene.phone.invoke)
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "invoke", invoke)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def reconcile_pending(checks, run, approval_id):
        # 동일한 확정 보고가 실행 종료 뒤에만 도착한다. 일정 반영 기한은 아직 남아 있다.
        first = await closed_result(checks, run)
        action = invoke.await_args.args[0]
        assert first.execution.phone.evidence.report == "pending"
        assert first.recheck.kind == "phone" and first.recheck.operation_id == action.operation_id
        assert first.execution.calendar is None and scene.resources.update_calls == 0
        calls = model.ainvoke.await_count
        await until(lambda: len(service.accepted) >= 2)
        scene.phone.publish(action, final_report(action))
        assert first.recheck.next_at <= scene.now() < scene.calendar_before
        checks.registry.collect()
        assert checks.providers.inputs(scene.scope, first.proposal_id).phone is scene.phone
        await checks.rechecks.drain_once()
        latest = await closed_result(checks, run)
        assert latest.closure_id == first.closure_id and latest.recheck.stopped == "verified"
        assert latest.execution.calendar is None and model.ainvoke.await_count == calls
        recover.assert_awaited_once_with(action)
        await until(lambda: len(service.accepted) >= 3)
        assert service.accepted == [
            (scene.scope, HandoffKey(kind="approval", reference_id=approval_id)),
            (scene.scope, HandoffKey(kind="result", reference_id=run.id, result_version=1)),
            (scene.scope, HandoffKey(kind="result", reference_id=run.id, result_version=2)),
        ]

    async def scenario():
        async with (
            serve(monkeypatch, scene, model, storage, **options) as (phone, checks),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=phone._transport.app),
                base_url=phone.base_url,
                headers=phone.headers,
            ) as tablet,
        ):
            before_wait, after_close = Pause(), Pause()
            save = checks.ledger.save

            async def staged(run_id, record, version):
                if record.get("waiting"):
                    await before_wait()
                await save(run_id, record, version)
                if "closed_check" in record:
                    await after_close()

            monkeypatch.setattr(checks.ledger, "save", staged)
            first, second = await asyncio.gather(
                phone.post(path(scene), json=body()), tablet.post(path(scene), json=body())
            )
            (run,) = checks.runs.values()
            assert first.status_code == second.status_code == 202
            assert first.json() == second.json() == {"run_id": str(run.id)}
            address = f"/api/runs/{run.id}"
            async with before_wait:
                assert (await tablet.get("/api/pending")).json() == []
                await checks.delivery.drain_once()
                service.submit.assert_not_awaited()
                assert any(
                    c.args[0] == scene.basis.source.facts and meeting in c.args[1].events
                    for c in find.call_args_list
                )
            await run.worker
            await until(lambda: bool(service.accepted))
            (pending,) = (await tablet.get("/api/pending")).json()
            assert pending == (await phone.get(address)).json()["booking_state"]["current"]
            approval_id = run.approval.approval_id
            scene.assert_read_only()
            invoke.assert_not_called()
            recover.assert_not_called()

            async def receive_before_close(delay):
                step = run.check.execution.phone
                assert delay == step.recheck.min_interval_seconds and not run.active
                assert step.evidence.report == "pending" and step.reads == 0
                action = invoke.await_args.args[0]
                scene.phone.publish(action, final_report(action))

            if first_report == "before_close":
                monkeypatch.setattr(check_execution, "sleep", receive_before_close)
            decision = asyncio.create_task(approve(tablet, run))
            async with after_close:
                # 종료 쓰기의 응답을 아직 받지 못한 프로세스도 조회 시 저장된 한 건을 사용한다.
                committed = (await phone.get(address)).json()
                assert committed["result_version"] == 1
            await decision
            assert committed == (await tablet.get(address)).json()
            if first_report == "before_close":
                recover.assert_awaited_once_with(invoke.await_args.args[0])
                assert (await closed_result(checks, run)).execution.phone.reads == 1
            else:
                recover.assert_not_called()
            if first_report == "pending":
                assert committed["booking_result"]["outcome"] == "UNKNOWN"
                await reconcile_pending(checks, run, approval_id)
                committed = (await phone.get(address)).json()
                assert committed == (await tablet.get(address)).json()
                assert committed["result_version"] == 2 and committed["status"] == "partial_failed"
                assert committed["booking_result"]["calendar"] == "failed"
                assert scene.resources.events[target] == original
                assert scene.resources.update_calls == scene.resources.verify_calls == 0
            else:
                await assert_handoffs(options, scene, run.id, approval_id, 1)
                assert committed["status"] == "completed"
                assert committed["booking_result"]["calendar"] == "updated"
                assert scene.resources.events[target].window.model_dump(mode="json") == SLOT
                assert scene.resources.update_calls == scene.resources.verify_calls == 1
            result = committed["booking_result"]
            assert result["outcome"] == "CONFIRMED"
            assert (
                result["confirmed_start"] == SLOT["start"]
                and result["confirmed_end"] == SLOT["end"]
            )
            assert scene.resources.events[key] == meeting
            # 발신 마감과 마지막 재조회가 끝나면 입력만 해제하고 접수 이력은 보존한다.
            checks.registry.collect()
            with pytest.raises(ProposalNotRegistered):
                checks.providers.inputs(scene.scope, scene.basis.proposal.proposal_id)
            assert (await phone.post(path(scene), json=body())).json() == first.json()
            invoke.assert_awaited_once()
            assert scene.phone.dial_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_meeting_alone_cannot_be_used_as_the_booking_even_after_restart(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    resources = scene.resources
    resources.targets[scene.basis.source.resource_id] = ()
    del resources.events[scene.account.account_id, scene.target.refs.event_id]
    conflict = scene.basis.conflict
    key = conflict.account_id, conflict.event_id
    meeting = resources.events[key].model_copy(deep=True)
    options = scenario_options(engine, scene)
    service = options["delivery"].handoff
    model = script(
        [call("inspect_booking", "target"), call("check_availability", "free")],
        [proposal()],
        "예약을 옮기고 캘린더도 바꿨어요.",
    )

    async def scenario():
        # 기존 30분 한도에서 조회 범위를 임의로 늘리거나 누락으로 단정하지 않는다.
        short = limits_for(scene)
        with pytest.raises(ValueError, match="조회 한도"):
            inputs_for(scene, source=options["source"], limits=short)
        limited = options | {"source": replace(options["source"], limits=short), "limits": short}
        async with serve(monkeypatch, scene, model, storage, **limited) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 503
            assert not checks.runs and not service.accepted
            model.ainvoke.assert_not_awaited()
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            resources.targets[scene.basis.source.resource_id] = None
            assert (await client.post(path(scene), json=body())).status_code == 503
            assert not checks.runs and not service.accepted
            resources.targets[scene.basis.source.resource_id] = ()
            # 접수 뒤 누락을 안내할 수 있어도 승인된 일정 쓰기의 원본으로는 쓸 수 없다.
            with pytest.raises(ResourceReadError, match="incomplete"):
                await options["source"].inspect_reference(
                    scene.scope, scene.basis.proposal.proposal_id
                )
            with monkeypatch.context() as patch:
                # 그래프 판정 직후 중단한다. 복원은 새 조회나 모델 응답에 의존하지 않는다.
                patch.setattr(Run, "_finish", AsyncMock())
                assert (await client.post(path(scene), json=body())).status_code == 202
                (run,) = checks.runs.values()
                await run.worker
                assert run.check_reason == "target_missing" and not run.result
                assert not run.approval and not service.accepted
                scene.assert_read_only()
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            view = (await client.get(f"/api/runs/{run.id}")).json()
            closed = await closed_result(checks, run)
            assert closed.reason == "target_missing" and not closed.resolve
            assert closed.missing == ("check",) and view["status"] == "failed"
            assert view["result_preview"]["notice"] == view["message"]
            assert "옮길 예약 일정" in view["message"] and "기존 예약" in view["message"]
            assert "바꿨어요" not in view["message"] and "booking_result" not in view
            assert (await client.get("/api/pending")).json() == []
            await until(lambda: bool(service.accepted))
            result = HandoffKey(kind="result", reference_id=run.id, result_version=1)
            assert service.accepted == [(scene.scope, result)]
            assert resources.events == {key: meeting} and model.ainvoke.await_count == 3
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_calendar_response_lost_then_restart_before_first_result_handoff(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    options = scenario_options(engine, scene)
    service = options["delivery"].handoff
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    scene.resources.lose_response = True
    update = scene.resources.update_guarded
    before_reply = Pause()

    async def delayed(*args, **kwargs):
        reply = await update(*args, **kwargs)
        await before_reply()
        return reply

    monkeypatch.setattr(scene.resources, "update_guarded", delayed)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            approval_id = run.approval.approval_id
            address = f"/api/runs/{run.id}"
            await until(lambda: bool(service.accepted))
            # 승인 인계는 마쳤다. 다음 결과의 선점 직전에 서버가 중단된다.
            before_handoff = Pause()
            monkeypatch.setattr(checks.delivery, "drain_once", before_handoff)
            decision = asyncio.create_task(approve(client, run))
            async with before_reply:
                event = scene.resources.events[scene.account.account_id, scene.target.refs.event_id]
                assert event.window.model_dump(mode="json") == SLOT
                scene.resources.incomplete = True
            await decision
            await before_handoff.reached.wait()
            first = await closed_result(checks, run)
            assert first.status == "partial_failed" and first.result_version == 1
            phone_id = first.execution.phone.action.operation_id
            calendar_id = first.execution.calendar.action.operation_id
            assert phone_id != calendar_id and first.recheck.operation_id == calendar_id
            assert (
                first.booking_result.outcome == "CONFIRMED"
                and first.booking_result.calendar == "unknown"
            )
            assert len(service.accepted) == 1 and first.result_notice.reference_id == run.id
            calls = model.ainvoke.await_count

        # 전송 서비스가 복구되기 전에 원본을 다시 확인한다. 미전송 v1은 v2로 교체돼야 한다.
        ready = Pause()
        drain = CheckDelivery.drain_once

        async def resume(delivery):
            await ready()
            await drain(delivery)

        monkeypatch.setattr(CheckDelivery, "drain_once", resume)
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            async with ready:
                previous = (await client.get(address)).json()
                assert previous["booking_result"] == first.booking_result.model_dump(mode="json")
                scene.resources.incomplete = False
                scene.clock = first.recheck.next_at
                await checks.rechecks.drain_once()
                latest = (await client.get(address)).json()
                assert latest["result_version"] == 2 and latest["status"] == "completed"
                assert latest["booking_result"]["calendar"] == "updated"
                final = await closed_result(checks, run)
                assert final.execution.phone.action.operation_id == phone_id
                assert final.execution.calendar.action.operation_id == calendar_id
            await assert_handoffs(options, scene, run.id, approval_id, 2)
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert scene.resources.verify_calls == 2

    asyncio.run(asyncio.wait_for(scenario(), 12))
