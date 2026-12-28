"""실행부의 일시 중단은 승인, 거절, 결과 대조에서 다르게 처리한다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts.proactivity import HandoffKey
from app.runtime import checkpoint
from app.runtime.check_delivery import CheckDelivery, DeliveryProviders

from .check_fakes import CheckExample
from .run_helpers import call, until
from .test_check_acceptance import body, path, serve
from .test_check_delivery import _handoff
from .test_check_execution import SLOT, approve, enable_execution, prepare, start


def test_offline_does_not_consume_a_decision_or_deliver_an_approval(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    ready = True
    execution = replace(enable_execution(scene), ready=lambda owner, pid: ready)
    handoff = _handoff(scene)

    async def scenario():
        nonlocal ready
        async with serve(monkeypatch, scene, model, storage, execution=None) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 503
            assert not checks.runs and not model.ainvoke.await_count

        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            url = f"/api/runs/{run.id}"
            decision = url + "/decision"
            approval = {"approval_id": str(run.approval.approval_id)}
            confirm = approval | {"approve": True, "option_id": "confirm_within_limits"}
            current = (await client.get("/api/pending")).json()
            assert len(current) == 1
            saved = await checks.ledger.body(run.id)
            delivery = CheckDelivery(
                checks, DeliveryProviders(handoff=handoff, resolve=AsyncMock())
            )
            (job,) = delivery._requests(run.id, saved)
            commit = checks.ledger.commit_check_transition

            async def disconnect(*args):
                nonlocal ready
                ready = False
                return await commit(*args)

            # 최종 재검사를 통과한 후, 결정 거래의 잠금을 잡기 전에 연결이 끊긴다.
            with monkeypatch.context() as patch:
                patch.setattr(checks.ledger, "commit_check_transition", disconnect)
                assert (await client.post(decision, json=confirm)).status_code == 503
            assert not ready and run.booking_view is None
            await delivery._deliver(job)
            assert delivery._retry and run._checking_wait
            assert (await client.post(decision, json=confirm)).status_code == 503
            assert (await client.get(url)).status_code == 503
            assert (await client.get("/api/pending")).status_code == 503
            await delivery.drain_once()
            handoff.submit.assert_not_awaited()
            assert await checks.ledger.body(run.id) == saved
            ready = True
            scene.clock += timedelta(seconds=5)
            await delivery.drain_once()
            handoff.submit.assert_awaited_once()
            assert (await client.get("/api/pending")).json() == current

        # 실행부가 없는 기동에서도 기존 요청의 조회와 같은 승인 ID의 거절은 보존한다.
        async with serve(monkeypatch, scene, model, storage, execution=None) as (client, checks):
            repeat = await client.post(path(scene), json={"request_id": str(run.request_id)})
            assert repeat.status_code == 202 and repeat.json()["run_id"] == str(run.id)
            assert (await client.post(decision, json=confirm)).status_code == 503
            reject = await client.post(decision, json=approval | {"approve": False})
            assert reject.status_code == 200 and reject.json()["status"] == "cancelled"
            assert (await client.get(url)).json() == reject.json()
            assert (await client.get("/api/pending")).json() == []
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_disconnect_after_binding_prevents_the_first_dial(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    model, provider = prepare("전화하지 못했어요."), enable_execution(scene)
    ready = True

    def disconnect(*args, **kwargs):
        nonlocal ready
        assert provider.bind(*args, **kwargs)
        ready = False
        return True

    async def scenario():
        execution = replace(provider, bind=disconnect, ready=lambda owner, pid: ready)
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await approve(client, run)
            assert not ready
            assert run.closed_check.execution.phone.dispatch == "not_sent"
            assert not run.closed_check.resolve and not run.closed_check.recheck
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("stage", ["final_read", "invalid_bind", "async_bind", "lost_response"])
def test_dispatch_boundary(monkeypatch, stage):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    if stage == "invalid_bind":
        execution = replace(execution, bind=lambda *a, **kw: {"permitted": False})
    elif stage == "async_bind":
        execution = replace(execution, bind=AsyncMock(return_value=True))
    invoke = scene.phone.invoke
    accounts = scene.resources.list_accounts

    async def lost_response(*args, **kwargs):
        await invoke(*args, **kwargs)
        raise TimeoutError

    send = AsyncMock(wraps=lost_response if stage == "lost_response" else invoke)
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "invoke", send)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, prepare("확인"), storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)

            async def final_read(owner):
                if run.check.execution and run.check.execution.phone.entered_at:
                    raise TimeoutError
                return await accounts(owner)

            if stage == "final_read":
                monkeypatch.setattr(scene.resources, "list_accounts", final_read)
            await approve(client, run, "inquire_only")
            closed = run.closed_check
            phone = closed.execution.phone
            assert phone.entered_at and not closed.recheck and scene.resources.update_calls == 0
            if stage == "lost_response":
                send.assert_awaited_once()
                recover.assert_awaited_once_with(send.await_args.args[0])
                assert scene.phone.dial_count == 1 and phone.dispatch == "sent"
                assert closed.booking_result.outcome == "ANSWERED"
            else:
                send.assert_not_called()
                recover.assert_not_called()
                assert scene.phone.dial_count == phone.reads == 0
                assert phone.dispatch == "not_sent" and closed.booking_result is None
                assert phone.evidence.reason == ("stopped" if stage == "final_read" else "denied")
                if stage == "async_bind":
                    execution.bind.assert_not_awaited()

    asyncio.run(asyncio.wait_for(scenario(), 10))


async def assert_result_once(checks, handoff, run):
    await until(lambda: len(handoff.accepted) >= 2)
    await checks.delivery.drain_once()
    key = HandoffKey(kind="result", reference_id=run.id, result_version=1)
    assert handoff.accepted[1:] == [(run.closed_check.scope, key)]
    assert handoff.submit.await_count == 2


@pytest.mark.parametrize(
    "error", [TimeoutError, ConnectionError, pytest.param(httpx.ReadError("응답 유실"), id="httpx")]
)
def test_read_failure_before_phone_entry_finishes_without_dial(monkeypatch, error):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    delivery = DeliveryProviders(handoff=_handoff(scene), resolve=AsyncMock())
    execution = enable_execution(scene)
    accounts = scene.resources.list_accounts

    async def scenario():
        async with serve(
            monkeypatch, scene, prepare(), storage, execution=execution, delivery=delivery
        ) as (client, checks):
            run = await start(client, checks, scene)
            await until(lambda: len(delivery.handoff.accepted) == 1)

            async def before_entry(owner):
                # 승인 심사는 통과하고, 결정이 저장된 다음 원본 조회에서만 실패한다.
                if run.check.execution:
                    raise error
                return await accounts(owner)

            monkeypatch.setattr(scene.resources, "list_accounts", before_entry)
            await approve(client, run)
            closed = run.closed_check
            assert closed and closed.status == "failed" and not closed.recheck
            assert closed.execution.blocked == "phone_unverified"
            assert closed.execution.phone.entered_at is None
            await assert_result_once(checks, delivery.handoff, run)
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    ("stage", "stop"), [("reserve", "offline"), ("enter", "offline"), ("enter", "deadline")]
)
def test_stop_before_calendar_entry_reports_confirmed_without_write(monkeypatch, stage, stop):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    delivery = DeliveryProviders(handoff=_handoff(scene), resolve=AsyncMock())
    ready = True
    execution = replace(enable_execution(scene), ready=lambda owner, pid: ready)
    claim = AsyncMock(wraps=execution.store.try_claim)
    monkeypatch.setattr(execution.store, "try_claim", claim)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")

    async def scenario():
        async with serve(
            monkeypatch, scene, model, storage, execution=execution, delivery=delivery
        ) as (client, checks):
            run = await start(client, checks, scene)
            await until(lambda: len(delivery.handoff.accepted) == 1)
            save = checks.ledger.save_execution

            async def stop_before_save(*args, **kwargs):
                nonlocal ready
                state = run.check.execution
                # 통화 결과 저장 후 첫 쓰기는 모델 요청 저장, 다음 쓰기는 원본 대조 후 진입이다.
                point = "enter" if state.calendar else "reserve"
                if state.phone.observed_at and not state.blocked and point == stage:
                    if stop == "offline":
                        ready = False
                    else:
                        scene.clock = state.grant.calendar.send_before
                return await save(*args, **kwargs)

            monkeypatch.setattr(checks.ledger, "save_execution", stop_before_save)
            await approve(client, run)
            closed = run.closed_check
            assert closed and closed.status == "partial_failed" and not closed.recheck
            assert closed.execution.blocked == "calendar_unverified"
            if stage == "reserve":
                assert closed.execution.calendar is None
            else:
                assert closed.execution.calendar.entered_at is None
            assert closed.booking_result.outcome == "CONFIRMED"
            assert closed.booking_result.calendar == "failed"
            await assert_result_once(checks, delivery.handoff, run)
            claim.assert_not_awaited()
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))
