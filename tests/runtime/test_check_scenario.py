"""실제 제안 저장소와 충돌 판정을 거쳐 전화·일정·알림 대역까지 한 실행으로 연결한다."""

import asyncio
from datetime import timedelta
from unittest.mock import Mock

import httpx

from app.contracts.booking import CallEvidence
from app.contracts.proactivity import HandoffKey
from app.proactivity import reasoning
from app.runtime import checkpoint
from app.runtime.check_delivery import CheckDelivery, DeliveryProviders

from .check_fakes import CheckExample, Pause
from .test_approval import call, until
from .test_check_acceptance import body, path, serve
from .test_check_delivery import _handoff
from .test_check_end_recovery import closed_result
from .test_check_execution import SLOT, approve, enable_execution, prepare, start
from .test_proposal_checks import limits_for
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def _providers(engine, scene, *, report=None):
    source = stored(engine, scene)
    return dict(
        source=source,
        execution=enable_execution(scene, report=report),
        limits=limits_for(scene),
        delivery=DeliveryProviders.with_store(handoff=_handoff(scene), store=source.store),
    )


async def _received(options, scene, run, approval_id, version):
    store = options["source"].store
    service = options["delivery"].handoff
    pid = scene.basis.proposal.proposal_id
    await until(lambda: store.get_proposal(scene.scope, pid).resolved_at is not None)
    await until(lambda: len(service.accepted) >= 2)
    assert service.accepted == [
        (scene.scope, HandoffKey(kind="approval", reference_id=approval_id)),
        (scene.scope, HandoffKey(kind="result", reference_id=run.id, result_version=version)),
    ]
    assert service.submit.await_count == 2


def test_two_devices_share_one_approval_and_one_confirmed_calendar_change(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    booking = CallEvidence.model_validate(scene.raw["report"])
    options = _providers(
        engine,
        scene,
        report=lambda action: booking.model_copy(update={"operation_id": action.operation_id}),
    )
    service = options["delivery"].handoff
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    conflict = scene.basis.conflict
    key = (conflict.account_id, conflict.event_id)
    meeting = scene.resources.events[key].model_copy(deep=True)
    find = Mock(wraps=reasoning.find)
    monkeypatch.setattr(reasoning, "find", find)
    publish = scene.phone.publish

    def late_report(action, evidence):
        # 확정 10:30:59, 마감 10:31, 보고 수신 10:32, 일정 반영 마감 10:40
        scene.clock = scene.dial_before + timedelta(minutes=1)
        publish(action, evidence)

    monkeypatch.setattr(scene.phone, "publish", late_report)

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
                assert (await tablet.get("/api/pending")).json() == [] and not service.accepted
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

            decision = asyncio.create_task(approve(tablet, run))
            async with after_close:
                # 종료 쓰기의 응답을 아직 받지 못한 프로세스도 조회 시 저장된 한 건을 사용한다.
                committed = (await phone.get(address)).json()
                assert committed["status"] == "completed"
            await decision
            await _received(options, scene, run, approval_id, 1)
            assert committed == (await tablet.get(address)).json()
            result = committed["booking_result"]
            assert result["outcome"] == "CONFIRMED" and result["calendar"] == "updated"
            assert (
                result["confirmed_start"] == SLOT["start"]
                and result["confirmed_end"] == SLOT["end"]
            )
            original = scene.resources.events[scene.account.account_id, scene.target.refs.event_id]
            assert original.window.model_dump(mode="json") == SLOT
            assert scene.resources.events[key] == meeting
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_calendar_response_lost_then_restart_before_first_result_handoff(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    options = _providers(engine, scene)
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
            await _received(options, scene, run, approval_id, 2)
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert scene.resources.verify_calls == 2

    asyncio.run(asyncio.wait_for(scenario(), 12))
