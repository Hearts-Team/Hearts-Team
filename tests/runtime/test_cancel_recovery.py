"""취소 확정과 실행 복원, 상태 조회, SSE가 같은 결과를 관측하는지 확인한다."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.core.run_access import AccessUnavailable, RunAccess, bind_access
from app.runtime import runs
from app.runtime.router import events

from .api_helpers import client_for, decide, run_client
from .run_helpers import Bank, call, question, script, start, until, use


async def approved_before_dispatch(storage, monkeypatch):
    run = start(storage)
    await run.worker
    # 승인 결정은 저장했지만 그래프에는 아직 전달하지 않은 구간에서 멈춘다.
    monkeypatch.setattr(run, "_unsafe_checkpoint", asyncio.Event().wait)
    async with run_client(run, storage) as client:
        assert (await decide(client, run, True)).status_code == 200
    saved = await storage.store.aget(runs.RUNS, str(run.id))
    assert saved.value["approval"]["status"] == "approved"
    return run


@pytest.mark.runtime_db
@pytest.mark.parametrize("legacy", [False, True], ids=["revoked", "legacy"])
def test_original_authority_required_for_approval_and_restart(reopen, monkeypatch, caplog, legacy):
    bank = Bank()
    model = script([call(amount=1)], "완료")
    use(monkeypatch, model, bank.spec())
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    access = RunAccess(key_id=uuid4())
    verify = AsyncMock(return_value=True)

    async def scenario():
        async with reopen() as storage:
            run = runs.Run(
                "보내 줘", "mock", owner, storage=storage, access=access, verify_access=verify
            )
            await run.worker
            assert run.waiting and not bank.sent
            assert str(access.key_id) not in run.view().model_dump_json()
            with bind_access(RunAccess(key_id=uuid4()), verify):
                async with client_for(owner, storage, {run.id: run}) as client:
                    for approve in (True, False):
                        assert (await decide(client, run, approve)).status_code == 403
                    assert run.waiting and not bank.sent
            with bind_access(access, verify):
                async with client_for(owner, storage, {run.id: run}) as client:
                    verify.side_effect = AccessUnavailable
                    assert (await decide(client, run, True)).status_code == 503
                    assert await anext(run.stream(0, access), None) is None
                    assert run.waiting and not bank.sent
                    verify.side_effect = None
                    # 승인 저장 뒤 아직 발신하지 않은 시점에서 서버를 내린다.
                    monkeypatch.setattr(run, "_unsafe_checkpoint", asyncio.Event().wait)
                    assert (await decide(client, run, True)).status_code == 200
                    await run.suspend()
            row = (await storage.store.aget(runs.RUNS, str(run.id))).value
            assert row["access"] == access.model_dump(mode="json")
            assert row["approval"]["status"] == "approved"
            if legacy:
                del row["access"]
                await storage.store.aput(runs.RUNS, str(run.id), row)

        async with reopen() as storage:
            # 구버전은 유효한 다른 키가 있어도 원본 발급 ID를 알 수 없다.
            check = AsyncMock(return_value=legacy)
            restored = (await runs.restore_runs(storage, None, check))[run.id]
            await restored.worker
            if legacy:
                check.assert_not_awaited()
            else:
                check.assert_awaited_with(access)
            assert restored.result.status == "cancelled" and not bank.sent
            assert model.ainvoke.await_count == 1
            assert run.id not in await runs.restore_runs(storage, None, verify)

    with caplog.at_level(logging.INFO, logger="uvicorn.error.hearts.events"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=10))
    assert "ACCESS_REVOKED" in caplog.text and str(access.key_id) not in caplog.text


@pytest.mark.runtime_db
@pytest.mark.parametrize("suspend_first", [False, True], ids=["cancel-first", "suspend-first"])
def test_cancel_survives_failed_cleanup_and_shutdown(reopen, monkeypatch, suspend_first, run_logs):
    bank = Bank()
    use(monkeypatch, script([call(amount=1)], "완료"), bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = await approved_before_dispatch(storage, monkeypatch)
            key = str(run.id)
            with monkeypatch.context() as fault:
                fault.setattr(
                    type(storage.saver), "adelete_thread", AsyncMock(side_effect=TimeoutError)
                )
                work = [run.cancel(), run.suspend()]
                if suspend_first:
                    work.reverse()
                await asyncio.gather(*work)
            assert run.view().status == "cancelled"
            assert run.view().summary.event_type == "task_cancelled"
            assert (await storage.store.aget(runs.RUNS, key)).value == {"terminal": "cancelled"}

        # 첫 복원에서도 정리가 실패하면 다음 복원까지 종료 표시만 남아야 한다.
        async with reopen() as storage:
            with monkeypatch.context() as fault:
                fault.setattr(
                    type(storage.saver), "adelete_thread", AsyncMock(side_effect=TimeoutError)
                )
                assert run.id not in await runs.restore_runs(storage, None)
            assert (await storage.store.aget(runs.RUNS, key)).value == {"terminal": "cancelled"}
        async with reopen() as storage:
            assert run.id not in await runs.restore_runs(storage, None)
            assert await storage.store.aget(runs.RUNS, key) is None
            assert await storage.saver.aget_tuple({"configurable": {"thread_id": key}}) is None
        assert not bank.sent
        failures = [e for e in run_logs() if e["stage"] == "cleanup"]
        assert len(failures) == 2
        assert all(e["run_id"] == key and e["error_code"] == "CLEANUP_FAILED" for e in failures)
        assert failures[0]["segment_id"] != failures[1]["segment_id"]

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.runtime_db
def test_unconfirmed_cancel_requires_new_decision_after_restart(reopen, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=1)], "완료"), bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = await approved_before_dispatch(storage, monkeypatch)
            async with run_client(run, storage) as client:
                with monkeypatch.context() as fault:
                    fault.setattr(type(storage.store), "aput", AsyncMock(side_effect=TimeoutError))
                    response = await client.post(f"/runs/{run.id}/cancel")
                assert response.status_code == 503
                assert not bank.sent

        # 취소 의사가 남지 않은 채 강제 종료되어도 이전 승인만으로 다시 보내지 않는다.
        async with reopen() as storage:
            active = await runs.restore_runs(storage, None)
            pending = active[run.id]
            await until(lambda: pending.waiting or pending.result)
            assert pending.waiting and not bank.sent
            assert pending.approval.action == run.approval.action
            assert pending.approval.approval_id != run.approval.approval_id
            async with client_for(run.task.scope, storage, active) as client:
                assert (await decide(client, run, True)).status_code == 409
                assert (await decide(client, pending, False)).status_code == 200
            await pending.worker
            assert not bank.sent

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("stage", ["pending", "approved"])
def test_delayed_save_cannot_overwrite_cancel(reopen, monkeypatch, stage):
    bank = Bank()
    use(monkeypatch, script([call(amount=1)]), bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            entered, release = asyncio.Event(), asyncio.Event()
            put = type(storage.store).aput
            writes = []

            async def delay(store, namespace, key, value, *args, **kwargs):
                if namespace == runs.RUNS:
                    if "terminal" not in value:
                        entered.set()
                        await release.wait()
                    writes.append(value.get("terminal") or value["approval"]["status"])
                await put(store, namespace, key, value, *args, **kwargs)

            monkeypatch.setattr(type(storage.store), "aput", delay)
            async with run_client(run, storage) as client:
                if stage == "approved":
                    # 결정 요청으로 시작된 실제 worker가 저장 중인 시점에 취소한다.
                    saving = asyncio.create_task(decide(client, run, True))
                else:
                    # 종료 절차에서 worker와 별도로 진행 중인 대기 상태 저장도 직렬화한다.
                    saving = asyncio.create_task(run.suspend())
                await entered.wait()
                cancelling = asyncio.create_task(client.post(f"/runs/{run.id}/cancel"))
                try:
                    if stage == "approved":
                        await until(lambda: run.worker.cancelling())
                    else:
                        await until(lambda: not run.waiting)
                    assert not writes and not cancelling.done()
                finally:
                    release.set()
                decision, result = await asyncio.gather(saving, cancelling)
                assert result.raise_for_status().json()["status"] == "cancelled"
                if stage == "approved":
                    assert decision.status_code == 503
            await run.suspend()  # 확정 뒤 서버를 종료해도 복원용 레코드를 다시 만들 수 없다.
            assert writes == [stage, "cancelled"]
            assert await storage.store.aget(runs.RUNS, str(run.id)) is None
            assert not bank.sent

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("kind", ["checkpoint", "graph", "approval", "clarification"])
def test_cancel_discards_late_read(reopen, monkeypatch, kind):
    bank = Bank()
    model = script([question() if kind == "clarification" else call(amount=1)])
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            entered = asyncio.Event()
            if kind == "checkpoint":
                owner, method = runs.Run, "_unsafe_checkpoint"
            elif kind == "graph":
                owner, method = type(storage.saver), "aget_tuple"
            else:
                owner, method = runs.AgentRuntime, f"pending_{kind}"
            read = getattr(owner, method)

            async def late_read(*args, **kwargs):
                value = await read(*args, **kwargs)
                if entered.is_set():
                    return value
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    # 저장소가 취소와 엇갈려 이미 읽은 값을 반환한다.
                    return value

            monkeypatch.setattr(owner, method, late_read)
            run = start(storage)
            await entered.wait()
            await run.cancel()
            assert run.view().status == "cancelled"
            assert model.ainvoke.await_count == (0 if kind in {"checkpoint", "graph"} else 1)
            assert not any(
                frame.startswith(("event: approval\n", "event: clarification\n"))
                for frame in run.events
            )
            assert run.approval is None and run.clarification is None
            assert not bank.sent

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("phase", ["waiting", "in-graph", "completing"])
def test_publish_one_result_only_after_commit(reopen, monkeypatch, phase):
    bank = Bank()
    model = script([call(amount=1)] if phase == "waiting" else "완료")
    in_graph = asyncio.Event()

    async def hold_model(*args, **kwargs):
        in_graph.set()
        await asyncio.Future()

    if phase == "in-graph":
        model.ainvoke.side_effect = hold_model
    use(monkeypatch, model, bank.spec())
    expected = "completed" if phase == "completing" else "cancelled"

    async def scenario():
        async with reopen() as storage:
            entered, release = asyncio.Event(), asyncio.Event()
            put = type(storage.store).aput
            writes = []

            async def hold(store, namespace, key, value, *args, **kwargs):
                if namespace == runs.RUNS and "terminal" in value:
                    writes.append(value["terminal"])
                    entered.set()
                    await release.wait()
                await put(store, namespace, key, value, *args, **kwargs)

            monkeypatch.setattr(type(storage.store), "aput", hold)
            cancel, arrived = runs.Run.cancel, []

            async def count_cancel(run, *, revoked=False):
                arrived.append(run.id)
                await cancel(run, revoked=revoked)

            monkeypatch.setattr(runs.Run, "cancel", count_cancel)
            run = start(storage)
            path = f"/runs/{run.id}"
            if phase == "waiting":
                await run.worker
                assert run.waiting
            elif phase == "in-graph":
                await in_graph.wait()
            else:
                await entered.wait()
            async with run_client(run, storage) as client:
                requests = [asyncio.create_task(client.post(path + "/cancel")) for _ in range(2)]
                try:
                    await entered.wait()
                    # 저장을 붙잡아 둔 동안 두 요청이 모두 들어와야 취소가 겹친다.
                    await until(lambda: len(arrived) == 2)
                    assert (await client.get(path)).json()["status"] == "running"
                    if phase == "waiting":
                        assert (await decide(client, run, True)).status_code == 409
                    assert not any(r.done() for r in requests)
                    assert not any(
                        "task_cancelled" in event or "task_completed" in event
                        for event in run.events
                    )
                    stream = (await events(run, len(run.events))).body_iterator
                    first = asyncio.create_task(anext(stream))
                    await asyncio.sleep(0)
                    assert not first.done()
                finally:
                    release.set()
                replies = await asyncio.gather(*requests)
                result = (await client.get(path)).raise_for_status().json()
                assert all(reply.raise_for_status().json() == result for reply in replies)
                assert result["status"] == expected
                assert result["summary"]["event_type"] == "task_" + expected
                assert "task_" + expected in await first
                (final,) = [frame async for frame in stream]
                assert final.startswith("event: result\n")
                assert json.loads(final.split("data: ", 1)[1]) == result
            assert writes == [expected] and not bank.sent
            history = await storage.activities.page(run.task.scope, limit=10, offset=0)
            assert len(history.items) == 1 and history.items[0].status == expected

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


@pytest.mark.parametrize("failure", ["write", "ack", "ack-and-read"])
def test_cancel_timeout_requires_confirmation_or_retry(reopen, monkeypatch, failure):
    bank = Bank()
    use(monkeypatch, script([call(amount=1)]), bank.spec())

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            path = f"/runs/{run.id}"
            put = type(storage.store).aput

            async def timeout(store, namespace, key, value, *args, **kwargs):
                if failure != "write":
                    await put(store, namespace, key, value, *args, **kwargs)
                raise TimeoutError

            async with run_client(run, storage) as client:
                with monkeypatch.context() as fault:
                    fault.setattr(type(storage.store), "aput", timeout)
                    if failure == "ack-and-read":
                        fault.setattr(
                            type(storage.store), "aget", AsyncMock(side_effect=TimeoutError)
                        )
                    response = await client.post(path + "/cancel")
                if failure != "ack":
                    assert response.status_code == 503
                    assert (await client.get(path)).json()["status"] == "running"
                    assert not any("task_cancelled" in event for event in run.events)
                    assert (await decide(client, run, True)).status_code == 409
                    response = await client.post(path + "/cancel")
                assert response.raise_for_status().json()["status"] == "cancelled"
                assert sum("task_cancelled" in event for event in run.events) == 1
                assert await storage.store.aget(runs.RUNS, str(run.id)) is None
                assert not bank.sent

    asyncio.run(asyncio.wait_for(scenario(), timeout=15))


def test_transient_failure_retries_only_the_end_marker(monkeypatch):
    model = script("완료")
    use(monkeypatch, model)

    async def scenario():
        storage = runs.memory_storage()
        original = type(storage.store).aput
        writes = []

        async def fail_once(store, namespace, key, value, *args, **kwargs):
            if namespace == runs.RUNS and "terminal" in value:
                writes.append(value)
                if len(writes) == 1:
                    raise TimeoutError
            await original(store, namespace, key, value, *args, **kwargs)

        monkeypatch.setattr(type(storage.store), "aput", fail_once)
        monkeypatch.setattr(runs, "END_RETRY_SECONDS", 0.01)
        run = start(storage)
        await until(lambda: run.result is not None)
        assert run.view().status == "completed"
        assert writes == [{"terminal": "completed"}] * 2
        assert sum("task_completed" in event for event in run.events) == 1
        assert model.ainvoke.await_count == 1

    asyncio.run(scenario())
