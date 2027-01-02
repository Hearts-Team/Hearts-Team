"""통화 기록의 첫 저장이나 삭제가 다른 요청과 경합할 때의 발신 및 복구."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.contracts import Action, Scope
from app.contracts.interfaces import ActionConflict
from app.integration.connectors.kat import CallSpec, KatClient, KatSettings
from app.interaction import phone
from app.interaction.phone import PhoneService
from tests.interaction.test_phone import FakeKat, sample_report


def approved_call():
    fake = FakeKat()
    fake.state = "COMPLETED"
    client = KatClient(
        KatSettings("fake", "https://example.org/kat/result", "z" * 40), httpx.MockTransport(fake)
    )
    spec = CallSpec(phone_number="01000000000", objective="영업시간 문의")
    action = Action(
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        task_id=uuid4(),
        operation_id=uuid4(),
        tool_name="make_phone_call",
        arguments=spec.model_dump(),
    )
    return PhoneService(client), fake, action, spec


@pytest.mark.parametrize("committed", [False, True], ids=["rolled-back", "ack-lost"])
def test_delete_failure_preserves_only_stored_result(monkeypatch, committed):
    async def scenario():
        service, fake, action, spec = approved_call()
        assert (await service.call_approved(action)).outcome == "unknown"
        app = FastAPI()
        app.post("/kat/result")(service.receive)
        key = str(action.operation_id)
        headers, body = sample_report(key)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as api:

            async def report():
                return (await api.post("/kat/result", headers=headers, json=body)).status_code

            assert await report() == 200
            old = await service.store.aget(phone.CALLS, key)
            delete = service.store.adelete
            started, release = asyncio.Event(), asyncio.Event()

            async def interrupted(store, namespace, key):
                if committed:
                    await delete(namespace, key)
                started.set()
                await release.wait()
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(type(service.store), "adelete", interrupted)
                request = asyncio.create_task(service.prepare(action.scope, spec))
                await asyncio.wait_for(started.wait(), 2)
                replay = asyncio.create_task(report())
                recovery = asyncio.create_task(service.recover(action))
                duplicate = asyncio.create_task(service.call_approved(action))
                await asyncio.sleep(0)
                try:
                    with pytest.raises(HTTPException, match="429"):
                        await service.prepare(action.scope, spec)
                finally:
                    release.set()
                    with pytest.raises(TimeoutError):
                        await request
                assert await replay == await report() == (404 if committed else 200)
            recovered = await service.recover(action)
            assert await recovery == await duplicate == recovered
            if committed:
                assert recovered.outcome == "unknown"
            else:
                assert (
                    recovered.outcome
                    == (await service.call_approved(action)).outcome
                    == "succeeded"
                )
                unchanged = await service.store.aget(phone.CALLS, key)
                assert unchanged.updated_at == old.updated_at
            admitted = await service.prepare(action.scope, spec)
            assert await service.store.aget(phone.CALLS, key) is None
            await service.restore(service.store)
            assert service.owned(action.scope, admitted.id).approval.status == "pending"
            assert len(fake.dials) == 1

    monkeypatch.setattr(phone, "MAX_CALLS", 1)
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    asyncio.run(scenario())


def test_status_check_during_first_save_keeps_the_approved_call(monkeypatch):
    async def scenario():
        service, fake, action, _ = approved_call()
        put = service.store.aput
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_first_write(store, namespace, key, value, *args, **kwargs):
            if namespace == phone.CALLS and not started.is_set():
                started.set()
                await release.wait()
            await put(namespace, key, value, *args, **kwargs)

        store = type(service.store)
        # 서버의 저장소처럼 보관 기한이 있어야 조회할 때 저장된 기록을 확인한다.
        monkeypatch.setattr(store, "ttl_config", {"default_ttl": 120})
        monkeypatch.setattr(store, "aput", slow_first_write)
        run = asyncio.create_task(service.call_approved(action))
        await asyncio.wait_for(started.wait(), 2)
        call = service.owned(action.scope, action.operation_id)
        status = asyncio.create_task(service.refresh(call))
        await asyncio.wait({status}, timeout=0.1)
        release.set()
        seen, result = await asyncio.wait_for(
            asyncio.gather(status, run, return_exceptions=True), 2
        )
        assert len(fake.dials) == 1
        assert seen.id == action.operation_id
        assert result.execution_confirmed

    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    asyncio.run(scenario())


@pytest.mark.parametrize("second", ["success", "timeout", "cancel"])
def test_overlapping_reads_share_only_a_new_successful_status(second):
    async def scenario():
        service, fake, action, spec = approved_call()
        fake.state = "ACCEPTED"
        draft = await service.prepare(action.scope, spec)
        call = service.owned(action.scope, draft.id)
        await service.decide(call, True)
        in_flight, queued = asyncio.Event(), asyncio.Event()
        readers = 10
        reads = waiters = 0

        async def transport(request):
            nonlocal reads
            if request.method == "GET":
                reads += 1
                if reads == 1:
                    # 첫 응답은 대기자들이 도착하기 전에 읽은 값이다.
                    fake.state = "RINGING"
                    stale = fake(request)
                    in_flight.set()
                    await queued.wait()
                    return stale
                if reads == 2:
                    if second == "timeout":
                        raise httpx.ReadTimeout("offline")
                    if second == "cancel":
                        raise asyncio.CancelledError
            return fake(request)

        service.client.transport = httpx.MockTransport(transport)
        initial = asyncio.create_task(service.refresh(call))
        await in_flight.wait()
        fake.state = "CONNECTED"

        async def read():
            nonlocal waiters
            waiters += 1
            if waiters == readers:
                queued.set()
            return await service.refresh(call)

        results = await asyncio.gather(*(read() for _ in range(readers)), return_exceptions=True)
        assert (await initial).status == "RINGING"
        if second == "timeout":
            error = results.pop(0)
            assert isinstance(error, HTTPException) and error.status_code == 502
        elif second == "cancel":
            assert isinstance(results.pop(0), asyncio.CancelledError)
        assert all(view.status == "CONNECTED" for view in results)
        shared_reads = 2 if second == "success" else 3
        assert reads == shared_reads
        fake.state = "IN_PROGRESS"
        assert (await service.refresh(call)).status == "IN_PROGRESS"
        assert reads == shared_reads + 1
        assert (await service.refresh(call, terminate=True)).status == "CANCELED"
        assert len(fake.dials) == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_same_operation_cannot_dial_twice_while_replacing_calls(monkeypatch):
    async def scenario():
        service, fake, action, spec = approved_call()
        for _ in range(2):
            old = await service.prepare(action.scope, spec)
            await service.decide(service.owned(action.scope, old.id), False)
        delete = service.store.adelete
        barrier = asyncio.Barrier(2)

        async def overlap(store, namespace, key):
            await asyncio.wait_for(barrier.wait(), 2)
            await delete(namespace, key)

        monkeypatch.setattr(type(service.store), "adelete", overlap)
        attempts = await asyncio.gather(
            service.call_approved(action), service.call_approved(action), return_exceptions=True
        )
        assert sum(isinstance(result, ActionConflict) for result in attempts) == 1
        assert len(fake.dials) == 1
        await service.restore(service.store)
        assert (await service.recover(action)).outcome == "unknown"
        assert (await service.call_approved(action)).outcome == "unknown"
        assert len(fake.dials) == 1

    monkeypatch.setattr(phone, "MAX_CALLS", 2)
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    asyncio.run(scenario())
