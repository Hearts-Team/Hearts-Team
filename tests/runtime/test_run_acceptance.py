"""최초 접수의 저장 시점과 재전송을 실제 라우터에서 확인한다."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage

from app.core.run_access import AccessRevoked, RunAccess
from app.runtime import router, runs

from .api_helpers import client_for
from .run_helpers import Bank, call, new_scope, script, use

BODY = {"message": "보내 줘", "mode": "mock"}


@pytest.mark.runtime_db
def test_only_one_server_can_restore_until_drain_finishes(reopen, monkeypatch):
    model, owner = script("완료"), new_scope()
    use(monkeypatch, model)

    async def scenario():
        async with reopen() as storage:
            seed = runs.Run(BODY["message"], "mock", owner, storage=storage)
            await seed.suspend()
        assert not model.ainvoke.await_count

        app, contender = FastAPI(), FastAPI()
        contender.state.phone = AsyncMock()
        draining, finish = asyncio.Event(), asyncio.Event()

        async def drain():
            draining.set()
            await finish.wait()

        app.state.phone = AsyncMock()
        app.state.phone.drain.side_effect = drain

        async def busy():
            with pytest.raises(RuntimeError, match="Runtime DB"):
                async with router.lifespan(contender):
                    pytest.fail("동일한 DB를 쓰는 두 번째 서버가 요청을 받았습니다.")
            contender.state.phone.restore.assert_not_awaited()

        async def serve():
            async with router.lifespan(app) as state:
                await busy()
                run = state["runs"][seed.id]
                await run.worker
                async with client_for(owner, state["storage"], state["runs"]) as client:
                    status = await client.get(f"/runs/{seed.id}")
                    assert status.json()["status"] == "completed"

        server = asyncio.create_task(serve())
        try:
            await asyncio.wait_for(draining.wait(), 5)
            await busy()
        finally:
            finish.set()
            await server

        async with router.lifespan(contender) as state:
            contender.state.phone.restore.assert_awaited_once()
            assert seed.id not in state["runs"] and model.ainvoke.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 15))


@asynccontextmanager
async def accepting(reopen):
    active = {}
    async with reopen() as storage, client_for(new_scope(), storage, active) as client:
        yield client, storage, active


def delay_write(monkeypatch, storage, *, commit=True):
    saving, release = asyncio.Event(), asyncio.Event()
    put = type(storage.store).aput

    async def delay(store, namespace, key, value, *args, **kwargs):
        if namespace == runs.RUNS and not saving.is_set():
            saving.set()
            await release.wait()
            if not commit:
                raise TimeoutError
        await put(store, namespace, key, value, *args, **kwargs)

    monkeypatch.setattr(type(storage.store), "aput", delay)
    return saving, release


def test_failed_first_write_releases_capacity_without_execution(reopen, monkeypatch):
    bank, model = Bank(), script([call(amount=3)], "완료")
    use(monkeypatch, model, bank.spec())
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with accepting(reopen) as (client, storage, active):
            with monkeypatch.context() as patch:

                async def fail(*args, **kwargs):
                    raise asyncio.CancelledError

                patch.setattr(type(storage.store), "aput", fail)
                response = await client.post("/runs", json=BODY)
                assert response.status_code == 503
            assert not active and not runs.run_capacity().full
            assert not await storage.store.asearch(runs.RUNS)
            assert not (await client.get("/runs/activities")).json()["items"]
            assert not bank.sent and not model.ainvoke.await_count
            assert (await client.post("/runs", json=BODY)).status_code == 202
            (run,) = active.values()
            await run.worker
            assert run.waiting
            await run.cancel()

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.runtime_db
def test_committed_write_with_lost_reply_is_confirmed_once(reopen, monkeypatch):
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        async with accepting(reopen) as (client, storage, active):
            put = type(storage.store).aput
            writes = []

            async def lose_reply(store, namespace, key, value, *args, **kwargs):
                await put(store, namespace, key, value, *args, **kwargs)
                if namespace == runs.RUNS and "terminal" not in value:
                    writes.append(key)
                    raise TimeoutError

            monkeypatch.setattr(type(storage.store), "aput", lose_reply)
            response = await client.post("/runs", json=BODY)
            assert response.status_code == 202
            (run,) = active.values()
            await run.worker
            assert writes == [response.json()["run_id"]]
            assert run.view().status == "completed" and model.ainvoke.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.runtime_db
def test_retry_after_lost_write_and_unavailable_read_leaves_no_orphan(reopen, monkeypatch):
    body = BODY | {"request_id": str(uuid4())}
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        async with accepting(reopen) as (client, storage, active):
            put = type(storage.store).aput

            async def lose_reply(*args, **kwargs):
                await put(*args, **kwargs)
                raise TimeoutError

            async def offline(*args, **kwargs):
                raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(type(storage.store), "aput", lose_reply)
                patch.setattr(type(storage.store), "aget", offline)
                response = await client.post("/runs", json=body)
                assert response.status_code == 503
                assert not active and not model.ainvoke.await_count

            (original,) = await storage.store.asearch(runs.RUNS)
            changed = await client.post("/runs", json=body | {"allow_phone_draft": True})
            assert changed.status_code == 409
            with pytest.raises(AccessRevoked):
                runs.Run(
                    body["message"],
                    "mock",
                    next(iter(storage.unconfirmed))[0],
                    storage=storage,
                    request_id=UUID(body["request_id"]),
                    access=RunAccess(key_id=uuid4()),
                )
            assert (await client.post("/runs", json=body)).status_code == 202
            (run,) = active.values()
            assert str(run.id) == original.key and not storage.unconfirmed
            await run.worker
            assert model.ainvoke.await_count == 1 and not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_retry_joins_first_write_even_at_capacity(reopen, monkeypatch):
    body = BODY | {"request_id": str(uuid4())}
    model = script()
    use(monkeypatch, model)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with accepting(reopen) as (client, storage, active):
            saving, commit = delay_write(monkeypatch, storage)
            finish = asyncio.Event()

            async def slow_model(*args, **kwargs):
                await finish.wait()
                return AIMessage(content="완료")

            model.ainvoke.side_effect = slow_model
            first = asyncio.create_task(client.post("/runs", json=body))
            await saving.wait()
            retry = asyncio.create_task(client.post("/runs", json=body))
            try:
                assert (await client.post("/runs", json=BODY)).status_code == 429
                for change in (
                    {"message": "다른 요청"},
                    {"voice": True},
                    {"mode": "openai"},
                    {"allow_phone_draft": True},
                ):
                    assert (await client.post("/runs", json=body | change)).status_code == 409
                assert not first.done() and not retry.done() and not model.ainvoke.await_count
                commit.set()
                a, b = await asyncio.wait_for(asyncio.gather(first, retry), 5)
                assert a.status_code == b.status_code == 202
                view = a.json()
                assert view == b.json() and "request_id" not in view
                assert view["status"] == "running"
                saved = await storage.store.aget(runs.RUNS, view["run_id"])
                assert saved.value["task"]["task_id"] == view["task_id"]
            finally:
                commit.set()
                finish.set()
            (run,) = active.values()
            await run.worker
            repeated = await client.post("/runs", json=body)
            assert repeated.json()["run_id"] == str(run.id)
            assert repeated.json()["status"] == "completed"
            assert model.ainvoke.await_count == 1
            other = run.task.scope.model_copy(update={"user_id": uuid4()})
            async with client_for(other, storage, active) as another:
                separate = await another.post("/runs", json=body)
                assert separate.status_code == 202 and separate.json()["run_id"] != str(run.id)
                await asyncio.gather(*(item.worker for item in active.values()))
            # ID가 없는 기존 클라이언트가 같은 문장을 다시 보내면 별개 실행이다.
            assert (await client.post("/runs", json=BODY)).status_code == 202
            await asyncio.gather(*(item.worker for item in active.values()))
            assert len(active) == model.ainvoke.await_count == 3

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("commit", [True, False])
def test_disconnected_start_leaves_only_confirmed_runs(reopen, monkeypatch, commit):
    body = BODY | {"request_id": str(uuid4())}
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        async with accepting(reopen) as (client, storage, active):
            saving, release = delay_write(monkeypatch, storage, commit=commit)
            request = asyncio.create_task(client.post("/runs", json=body))
            await saving.wait()
            (run,) = active.values()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            release.set()
            await run.worker
            assert not run.active
            if commit:
                retry = await client.post("/runs", json=body)
                assert retry.status_code == 202 and retry.json()["run_id"] == str(run.id)
                assert model.ainvoke.await_count == 1
            else:
                assert not active and not model.ainvoke.await_count
                await run.suspend()
                assert not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), 15))
