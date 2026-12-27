"""추가 답변을 저장하지 못해도 질문을 잃거나 후속 작업을 두 번 실행하지 않는다."""

import asyncio
import json
from unittest.mock import Mock

import pytest

from app.runtime import runs

from .api_helpers import client_for, run_client
from .run_helpers import question, script, start, until, use


async def waiting(storage, monkeypatch, *, choice=False):
    options = ["월요일", "화요일"] if choice else []
    model = script([question(options=options)], "완료")
    use(monkeypatch, model)
    run = start(storage)
    await run.worker
    answer = {"option_id": "opt_2"} if choice else {"text": "화요일"}
    answer["question_id"] = str(run.pending_question.question_id)
    return run, model, f"/runs/{run.id}", answer


def delay_answer(monkeypatch, storage, *, commit=False):
    """첫 답변 쓰기만 지연한다. commit이면 반영 후 응답만 유실한다."""
    entered, release = asyncio.Event(), asyncio.Event()
    put = type(storage.store).aput

    async def delay(store, namespace, key, value, *args, **kwargs):
        if namespace == runs.RUNS and value.get("answer") and not entered.is_set():
            entered.set()
            await release.wait()
            if commit:
                await put(store, namespace, key, value, *args, **kwargs)
            raise TimeoutError
        await put(store, namespace, key, value, *args, **kwargs)

    monkeypatch.setattr(type(storage.store), "aput", delay)
    return entered, release


def test_failed_answer_keeps_question_and_allows_retry(reopen, monkeypatch):
    async def scenario():
        async with reopen() as storage:
            run, model, path, body = await waiting(storage, monkeypatch, choice=True)
            original = run.pending_question
            _, release = delay_answer(monkeypatch, storage)
            release.set()
            async with run_client(run, storage) as client:
                response = await client.post(path + "/answer", json=body)
                assert response.status_code == 503
                assert "화요일" not in response.text
                view = (await client.get(path)).json()
                assert view["status"] == "waiting_clarification"
                assert view["clarification"] == original.model_dump(mode="json")
                assert not run.active and run.answer is None and not run.expiry.cancelled()
                assert model.ainvoke.await_count == 1 and not run.result
                assert not (await client.get("/runs/activities")).json()["items"]
                saved = await storage.store.aget(runs.RUNS, str(run.id))
                assert saved.value["waiting"] and saved.value["answer"] is None
                assert saved.value["clarification"] == view["clarification"]
                assert (await client.post(path + "/answer", json=body)).status_code == 200
                await run.worker
                assert run.result.status == "completed"
                assert model.ainvoke.await_count == 2
                assert json.loads(model.ainvoke.await_args.args[0][-1].text) == {"answer": "화요일"}

    asyncio.run(asyncio.wait_for(scenario(), 15))


def test_answer_lost_ack_is_confirmed_before_resuming_once(reopen, monkeypatch):
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with reopen() as storage:
            run, model, path, body = await waiting(storage, monkeypatch)
            entered, release = delay_answer(monkeypatch, storage, commit=True)
            async with run_client(run, storage) as client:
                pending = asyncio.create_task(client.post(path + "/answer", json=body))
                await entered.wait()
                try:
                    assert not pending.done() and model.ainvoke.await_count == 1
                    assert (await client.get(path)).status_code == 503
                    assert (await client.post(path + "/answer", json=body)).status_code == 409
                finally:
                    release.set()
                assert (await pending).status_code == 200
                await run.worker
                assert run.result.status == "completed" and model.ainvoke.await_count == 2
                assert (await client.post(path + "/answer", json=body)).status_code == 409
                assert not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("commit", [False, True])
def test_unavailable_read_blocks_replacement_and_releases_slot(reopen, monkeypatch, commit):
    monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with reopen() as storage:
            run, model, path, body = await waiting(storage, monkeypatch)
            _, release = delay_answer(monkeypatch, storage, commit=commit)
            release.set()
            get = type(storage.store).aget
            offline = True

            async def read(store, namespace, key, *args, **kwargs):
                if namespace == runs.RUNS and offline:
                    raise TimeoutError
                return await get(store, namespace, key, *args, **kwargs)

            monkeypatch.setattr(type(storage.store), "aget", read)
            async with run_client(run, storage) as client:
                assert (await client.post(path + "/answer", json=body)).status_code == 503
                assert (await client.get(path)).status_code == 503
                other = body | {"text": "월요일"}
                assert (await client.post(path + "/answer", json=other)).status_code == 503
                assert not runs.run_capacity().full and not run.result
                slot = runs.run_capacity().reserve()
                offline = False
                await until(lambda: not run.answer_unconfirmed)
                assert model.ainvoke.await_count == 1
                if commit:
                    assert not run.waiting and not run.active
                    assert (await client.post(path + "/answer", json=body)).status_code == 409
                else:
                    assert run.waiting and not run.active
                runs.run_capacity().release(slot)
                if not commit:
                    assert (await client.post(path + "/answer", json=body)).status_code == 200
                await run.worker
                assert model.ainvoke.await_count == 2 and not runs.run_capacity().full
                assert json.loads(model.ainvoke.await_args.args[0][-1].text) == {"answer": "화요일"}

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.parametrize("stop", ["cancel", "cancel_committed", "expire", "disconnect"])
def test_failed_answer_racing_stop_or_disconnect(reopen, monkeypatch, stop):
    async def scenario():
        async with reopen() as storage:
            run, model, path, body = await waiting(storage, monkeypatch)
            cancelling = stop in {"cancel", "cancel_committed"}
            entered, release = delay_answer(monkeypatch, storage, commit=stop == "cancel_committed")
            async with run_client(run, storage) as client:
                request = asyncio.create_task(client.post(path + "/answer", json=body))
                await entered.wait()
                if cancelling:
                    cancel = asyncio.create_task(client.post(path + "/cancel"))
                    await until(lambda: run.worker.cancelling())
                elif stop == "expire":
                    clock = Mock()
                    clock.now.return_value = run.clarification.expires_at
                    monkeypatch.setattr(runs, "datetime", clock)
                else:
                    request.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await request
                    assert (await client.get(path)).status_code == 503
                release.set()
                if stop == "disconnect":
                    await run.worker
                    assert run.waiting and not run.active and model.ainvoke.await_count == 1
                    assert (await client.post(path + "/answer", json=body)).status_code == 200
                    await run.worker
                    assert model.ainvoke.await_count == 2
                    return
                assert (await request).status_code == 503
                if cancelling:
                    assert (await cancel).status_code == 200
                await until(lambda: run.result)
                await run.worker
                assert run.result.status == "cancelled" and not run.waiting
                assert (await client.post(path + "/answer", json=body)).status_code == 409
                assert model.ainvoke.await_count == 1 and not run.active
                assert not await storage.store.asearch(runs.RUNS)

    asyncio.run(asyncio.wait_for(scenario(), 15))


@pytest.mark.runtime_db
@pytest.mark.parametrize("commit", [False, True])
def test_shutdown_during_write_preserves_actual_record(reopen, monkeypatch, commit):
    async def scenario():
        async with reopen() as storage:
            run, model, path, body = await waiting(storage, monkeypatch)
            original = run.pending_question
            entered, release = delay_answer(monkeypatch, storage, commit=commit)
            async with run_client(run, storage) as client:
                request = asyncio.create_task(client.post(path + "/answer", json=body))
                await entered.wait()
                shutdown = asyncio.create_task(run.suspend())
                await until(lambda: run.worker.cancelling())
                release.set()
                await shutdown
                assert (await request).status_code == 503
            assert not run.active and model.ainvoke.await_count == 1

        async with reopen() as storage:
            active = await runs.restore_runs(storage, None)
            restored = active[run.id]
            async with client_for(run.task.scope, storage, active) as client:
                if not commit:
                    assert restored.pending_question == original
                retry = await client.post(path + "/answer", json=body)
                assert retry.status_code == (409 if commit else 200)
                await restored.worker
                assert restored.result.status == "completed" and model.ainvoke.await_count == 2

    asyncio.run(asyncio.wait_for(scenario(), 15))
