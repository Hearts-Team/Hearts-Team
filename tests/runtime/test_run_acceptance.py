"""최초 접수의 저장 시점과 재전송을 실제 라우터에서 확인한다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.runtime import runs

from .test_approval import Bank, call, script, use
from .test_approval import reopen as reopen
from .test_decision_concurrency import client_for

BODY = {"message": "보내 줘", "mode": "mock"}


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


def test_acceptance_waits_for_first_write_but_not_model(reopen, monkeypatch):
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        active, finish = {}, asyncio.Event()
        async with reopen() as storage, client_for(owner, storage, active) as client:
            saving, commit = delay_write(monkeypatch, storage)
            invoke = model.ainvoke

            async def slow_model(*args, **kwargs):
                await finish.wait()
                return await invoke(*args, **kwargs)

            monkeypatch.setattr(model, "ainvoke", slow_model)
            pending = asyncio.create_task(client.post("/runs", json=BODY))
            try:
                await saving.wait()
                done, _ = await asyncio.wait([pending], timeout=0.05)
                assert not done
                commit.set()
                response = await asyncio.wait_for(pending, 5)
                assert response.status_code == 202
                view = response.json()
                assert view["status"] == "running"
                saved = await storage.store.aget(runs.RUNS, view["run_id"])
                assert saved.value["task"]["task_id"] == view["task_id"]
            finally:
                commit.set()
                finish.set()
                await asyncio.gather(*(run.worker for run in active.values()))
            assert invoke.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
def test_failed_first_write_releases_capacity_without_execution(reopen, monkeypatch, failure):
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    bank, model = Bank(), script([call(amount=3)], "완료")
    use(monkeypatch, model, bank.spec())
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        active = {}
        async with reopen() as storage, client_for(owner, storage, active) as client:
            with monkeypatch.context() as patch:

                async def fail(*args, **kwargs):
                    raise failure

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


@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
def test_committed_write_with_lost_reply_is_confirmed_once(reopen, monkeypatch, failure):
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        active = {}
        async with reopen() as storage, client_for(owner, storage, active) as client:
            put = type(storage.store).aput
            writes = []

            async def lose_reply(store, namespace, key, value, *args, **kwargs):
                await put(store, namespace, key, value, *args, **kwargs)
                if namespace == runs.RUNS and "terminal" not in value:
                    writes.append(key)
                    raise failure

            monkeypatch.setattr(type(storage.store), "aput", lose_reply)
            response = await client.post("/runs", json=BODY)
            assert response.status_code == 202
            (run,) = active.values()
            await run.worker
            assert writes == [response.json()["run_id"]]
            assert run.view().status == "completed" and model.ainvoke.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_retry_after_lost_write_and_unavailable_read_leaves_no_orphan(reopen, monkeypatch):
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    body = BODY | {"request_id": str(uuid4())}
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        active = {}
        async with reopen() as storage, client_for(owner, storage, active) as client:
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
            assert (await client.post("/runs", json=body)).status_code == 202
            (run,) = active.values()
            assert str(run.id) == original.key and not storage.unconfirmed
            await run.worker
            assert model.ainvoke.await_count == 1 and not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_retry_joins_first_write_even_at_capacity(reopen, monkeypatch):
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    other = owner.model_copy(update={"user_id": uuid4()})
    body = BODY | {"request_id": str(uuid4())}
    model = script("완료", "완료", "완료")
    use(monkeypatch, model)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        active = {}
        async with reopen() as storage, client_for(owner, storage, active) as client:
            saving, commit = delay_write(monkeypatch, storage)
            first = asyncio.create_task(client.post("/runs", json=body))
            await saving.wait()
            retry = asyncio.create_task(client.post("/runs", json=body))
            try:
                assert (await client.post("/runs", json=BODY)).status_code == 429
                for change in ({"message": "다른 요청"}, {"voice": True}, {"mode": "openai"}):
                    assert (await client.post("/runs", json=body | change)).status_code == 409
                assert not first.done() and not retry.done() and not model.ainvoke.await_count
            finally:
                commit.set()
            a, b = await asyncio.gather(first, retry)
            assert a.status_code == b.status_code == 202
            assert a.json() == b.json() and "request_id" not in a.json()
            (run,) = active.values()
            await run.worker
            repeated = await client.post("/runs", json=body)
            assert repeated.json()["run_id"] == str(run.id)
            assert repeated.json()["status"] == "completed"
            assert model.ainvoke.await_count == 1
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
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    body = BODY | {"request_id": str(uuid4())}
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        active = {}
        async with reopen() as storage, client_for(owner, storage, active) as client:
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
