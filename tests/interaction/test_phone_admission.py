"""통화 기록 삭제가 실패하거나 결과와 경합할 때의 발신 및 복구."""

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
