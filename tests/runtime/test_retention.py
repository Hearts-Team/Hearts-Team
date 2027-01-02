"""Runtime의 마지막 저장 후 만료 경계. 수거 시각과 관계없이 복원할 수 없어야 한다."""

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import deploy_check
from app.contracts import ApprovalStatus
from app.core.database import booking_database
from app.integration.connectors.kat import CallSpec, Receipt
from app.interaction import phone
from app.interaction.phone import PhoneService, phone_tool
from app.runtime import checkpoint, runs
from tools.memory_lab import db

from .api_helpers import run_client
from .crash_server import kill_server, server, start_transfer
from .run_helpers import Bank, call, new_scope, script, start, until, use

DATABASE = os.getenv(db.TEST_URL)
pytestmark = [
    pytest.mark.runtime_db,
    pytest.mark.skipif(not (DATABASE and os.getenv(db.TEST_STATE)), reason="격리 PostgreSQL 필요"),
]


@pytest.fixture
def storage(monkeypatch):
    with db.connect(Path(os.environ[db.TEST_STATE]), DATABASE):
        monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)
        yield checkpoint.open_storage


async def expire(s, *ids):
    async with s.store.conn.connection() as conn:
        cursor = await conn.execute(
            "UPDATE store SET expires_at=now(), updated_at=now()-interval '2 hours', "
            "created_at=now()-interval '3 hours' WHERE prefix IN ('runs','phone_calls') "
            "AND key=ANY(%s) RETURNING ttl_minutes",
            ([str(i) for i in ids],),
        )
        rows = await cursor.fetchall()
        assert len(rows) == len(ids) and all(r["ttl_minutes"] == 120 for r in rows)


async def counts(s, run_id):
    async with s.store.conn.connection() as conn:
        cursor = await conn.execute(
            "SELECT (SELECT count(*) FROM store WHERE prefix='runs' AND key=%(id)s) AS run, "
            "(SELECT count(*) FROM checkpoints WHERE thread_id=%(id)s) AS graph, "
            "(SELECT count(*) FROM checkpoint_blobs WHERE thread_id=%(id)s) AS blobs, "
            "(SELECT count(*) FROM checkpoint_writes WHERE thread_id=%(id)s) AS writes",
            {"id": str(run_id)},
        )
        return tuple((await cursor.fetchone()).values())


async def sweep(s, key):
    # 다른 시험에서 남긴 만료 활동도 함께 삭제될 수 있다. 대상 행을 직접 확인한다.
    assert await s.store.sweep_ttl() >= 1
    async with s.store.conn.connection() as conn:
        row = await conn.execute(
            "SELECT 1 FROM store WHERE prefix IN ('runs','phone_calls') AND key=%s",
            (str(key),),
        )
        assert await row.fetchone() is None


def test_reopen_shortens_only_legacy_runs_and_calls_from_last_write(storage):
    async def scenario():
        async with storage() as s:
            for name in ("runs", "phone_calls", "activities.test"):
                for age in (119, 120):
                    await s.store.aput(tuple(name.split(".")), str(age), {"age": age}, ttl=48 * 60)
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE store SET updated_at=now()-make_interval(mins => key::int), "
                    "expires_at=now()+interval '48 hours'-make_interval(mins => key::int) "
                    "WHERE prefix IN ('runs','phone_calls','activities.test') AND key IN ('119','120')"
                )

        async with storage() as s:
            for name in ("runs", "phone_calls"):
                assert await s.store.aget((name,), "119")
                assert await s.store.aget((name,), "120") is None
                await s.store.adelete((name,), "119")
            await sweep(s, "120")
            for key in ("119", "120"):
                assert await s.store.aget(("activities", "test"), key)
                await s.store.adelete(("activities", "test"), key)

    asyncio.run(scenario())


def test_old_pending_approval_cannot_be_extended_by_restart(storage, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=3)], "만료 확인"), bank.spec())

    async def scenario():
        async with storage() as s:
            job = start(s)
            await job.worker
            job.approval = job.approval.model_copy(
                update={"expires_at": job.approval.expires_at + timedelta(hours=23, minutes=30)}
            )
            await job.suspend()
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE store SET updated_at=now()-interval '31 minutes' "
                    "WHERE prefix='runs' AND key=%s",
                    (str(job.id),),
                )
        async with storage() as s:
            resumed = (await runs.restore_runs(s, None))[job.id]
            await until(lambda: resumed.result is not None)
            await resumed.worker
            assert resumed.approval.status == ApprovalStatus.EXPIRED and not bank.sent

    asyncio.run(scenario())


def test_before_sweep_expired_work_is_not_restored(storage, monkeypatch):
    bank = Bank()
    bank.block = True
    model = script([call(amount=3)], "이어서 실행하면 안 됨")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with storage() as s:
            sent = start(s)
            await sent.worker
            assert sent.decide(ApprovalStatus.APPROVED)
            await until(lambda: bank.sent)
            await sent.suspend()
            await expire(s, sent.id)
            assert all(await counts(s, sent.id))

        async with storage() as s:
            assert not await runs.restore_runs(s, None)
            assert await s.store.aget(runs.RUNS, str(sent.id)) is None
            await sweep(s, sent.id)
            assert not any(await counts(s, sent.id))
        assert len(bank.sent) == 1 and model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_sweep_skips_locked_call_and_rechecks_expiry_after_unlock(storage):
    async def scenario():
        async with storage() as s:
            locked, renewed, free, run = [str(uuid4()) for _ in range(4)]
            calls = ("phone_calls",)
            for key in (locked, renewed, free):
                await s.store.aput(calls, key, {})
            await s.store.aput(runs.RUNS, run, {})
            await expire(s, locked, renewed, free, run)
            async with s.store.conn.connection() as conn, conn.transaction():
                await conn.execute(
                    "SELECT key FROM store WHERE prefix='phone_calls' AND key=ANY(%s) FOR UPDATE",
                    ([locked, renewed],),
                )
                assert await s.store.sweep_ttl() >= 2
                rows = await conn.execute(
                    "SELECT key FROM store WHERE key=ANY(%s)", ([locked, renewed, free, run],)
                )
                assert {row["key"] for row in await rows.fetchall()} == {locked, renewed}
                assert await s.store.aget(calls, locked) is None
                await conn.execute(
                    "UPDATE store SET expires_at=now()+interval '1 hour' "
                    "WHERE prefix='phone_calls' AND key=%s",
                    (renewed,),
                )
            await sweep(s, locked)
            assert await s.store.aget(calls, renewed)
            await s.store.adelete(calls, renewed)

    asyncio.run(scenario())


def test_memory_cleanup_failure_still_removes_run_and_graph(storage, monkeypatch):
    async def scenario():
        async with storage() as s:
            job = runs.Run("일정 알려줘", "mock", new_scope(), storage=s)
            await job.worker
            await job.suspend()
            await expire(s, job.id)
            assert all(await counts(s, job.id))
            monkeypatch.setattr(
                checkpoint, "delete_expired_memories", AsyncMock(side_effect=TimeoutError)
            )
            with pytest.raises(TimeoutError):
                await s.store.sweep_ttl()
            assert not any(await counts(s, job.id))

    asyncio.run(scenario())


def test_sweep_removes_only_expired_graph_and_retries_on_failure(storage, monkeypatch):
    async def scenario():
        owner = new_scope()
        async with storage() as s:
            old, live = [runs.Run("일정 알려줘", "mock", owner, storage=s) for _ in range(2)]
            await asyncio.gather(old.worker, live.worker)
            await old.suspend()
            await live.suspend()
            await s.store.aput(("memories",), str(old.id), {"keep": True}, ttl=None)
            expired = ("memories", str(owner.user_id), str(owner.assistant_id), "none")
            await s.store.aput(
                expired, str(old.id), {"expires_at": "2000-01-01T00:00:00Z"}, ttl=None
            )
            await expire(s, old.id)
            original = await counts(s, old.id)
            assert all(original)
            delete = type(s.saver).adelete_thread

            async def fail_after_delete(saver, thread_id):
                await delete(saver, thread_id)
                raise TimeoutError

            with monkeypatch.context() as fault:
                fault.setattr(type(s.saver), "adelete_thread", fail_after_delete)
                with pytest.raises(TimeoutError):
                    await s.store.sweep_ttl()
            assert await counts(s, old.id) == original
            assert await s.store.aget(expired, str(old.id)) is None
            assert await s.store.aget(runs.RUNS, str(old.id)) is None
            await sweep(s, old.id)
            assert await s.store.sweep_ttl() == 0
            assert not any(await counts(s, old.id))
            assert all(await counts(s, live.id))
            assert await s.store.aget(("memories",), str(old.id))
            await s.store.adelete(("memories",), str(old.id))
            saved = await s.store.aget(runs.RUNS, str(live.id))
            async with s.store.conn.connection() as conn:
                row = await (
                    await conn.execute("SELECT expires_at FROM store WHERE key=%s", (str(live.id),))
                ).fetchone()
            assert row["expires_at"] == saved.updated_at + timedelta(hours=2)

        async with storage() as s:
            pending = await runs.restore_runs(s, None)
            assert list(pending) == [live.id]
            assert pending[live.id].pending_question == live.pending_question
            await pending[live.id].cancel()

    asyncio.run(scenario())


def test_expired_call_hidden_before_sweep_and_after_restart(storage):
    async def scenario():
        owner = new_scope()
        client = Mock()
        async with storage() as s:
            service = PhoneService(client)
            await service.restore(s.store)
            view = await service.prepare(
                owner, CallSpec(phone_number="01000000000", objective="시험")
            )
            draft = service.owned(owner, view.id)
            await service.decide(draft, False)
            await expire(s, view.id)
            with pytest.raises(HTTPException) as missing:
                await service.refresh(draft)
            assert missing.value.status_code == 404 and view.id not in service.calls

        async with storage() as s:
            cold = PhoneService(client)
            await cold.restore(s.store)
            assert view.id not in cold.calls
            await sweep(s, view.id)
            with pytest.raises(HTTPException):
                cold.owned(owner, view.id)
        client.make_phone_call.assert_not_called()

    asyncio.run(scenario())


def test_expired_run_does_not_erase_valid_receipt_or_redial(storage, monkeypatch):
    async def polling(group, request_id):
        await asyncio.Event().wait()

    async def scenario():
        owner = new_scope()
        client = Mock()
        receipt = Receipt(requestId=uuid4(), status="ACCEPTED")
        client.setup = AsyncMock(return_value=(1, 2, 3))
        client.make_phone_call = AsyncMock(return_value=receipt)
        client.get_call_status = AsyncMock(side_effect=polling)
        async with storage() as s:
            service = PhoneService(client)
            await service.restore(s.store)
            model = script([call("make_phone_call", phone_number="01000000000", objective="시험")])
            use(monkeypatch, model, phone_tool(service))
            job = runs.Run("전화 걸어줘", "mock", owner, storage=s)
            await job.worker
            action = job.approval.action
            assert job.decide(ApprovalStatus.APPROVED)
            await until(lambda: client.get_call_status.await_count)
            await job.suspend()
            await expire(s, job.id)
            await sweep(s, job.id)
        async with storage() as s:
            client.get_call_status = AsyncMock(
                return_value=receipt.model_copy(update={"status": "BUSY"})
            )
            after = PhoneService(client)
            await after.restore(s.store)
            assert not await runs.restore_runs(s, after)
            result = await after.recover(action)
            assert result.execution_confirmed and result.data["status"] == "BUSY"
            client.get_call_status.assert_awaited_once_with(1, receipt.requestId)
            await expire(s, action.operation_id)
            await sweep(s, action.operation_id)
            unknown = await after.recover(action)
            assert unknown.outcome == "unknown" and not unknown.data
            assert action.operation_id not in after.calls
            client.make_phone_call.assert_awaited_once()

    asyncio.run(scenario())


def test_expiry_while_waiting_cannot_resave_or_answer(storage):
    async def scenario():
        owner = new_scope()
        async with storage() as s:
            job = runs.Run("일정 알려줘", "mock", owner, storage=s, request_id=uuid4())
            await job.worker
            path = f"/runs/{job.id}"
            question = job.pending_question
            await expire(s, job.id)
            async with run_client(job, s) as client:
                replay = {
                    "message": "일정 알려줘",
                    "mode": "mock",
                    "request_id": str(job.request_id),
                }
                assert (await client.post("/runs", json=replay)).status_code == 404
                assert (await client.get(path)).status_code == 404
                assert (await client.get(path + "/events")).status_code == 404
                answer = {"question_id": str(question.question_id), "option_id": "opt_1"}
                assert (await client.post(path + "/answer", json=answer)).status_code == 404
            await job.suspend()
            assert not job.lookups
            await sweep(s, job.id)
            assert not any(await counts(s, job.id))

    asyncio.run(scenario())


def test_unconfirmed_retention_does_not_consume_input(storage, monkeypatch):
    async def scenario():
        owner = new_scope()
        async with storage() as s:
            job = runs.Run("일정 알려줘", "mock", owner, storage=s)
            await job.worker
            path = f"/runs/{job.id}"
            q = job.pending_question
            answer = {"question_id": str(q.question_id), "option_id": "opt_1"}
            async with run_client(job, s) as client:
                with monkeypatch.context() as fault:
                    fault.setattr(s.store, "has_live_run", AsyncMock(side_effect=TimeoutError))
                    assert (await client.get(path)).status_code == 503
                    assert (await client.post(path + "/answer", json=answer)).status_code == 503
                    # API 확인 직후, worker가 저장하기 전에만 조회가 실패해도 입력을 보존한다.
                    fault.setattr(
                        s.store, "has_live_run", AsyncMock(side_effect=[True, TimeoutError])
                    )
                    assert (await client.post(path + "/answer", json=answer)).status_code == 503
                assert job.pending_question == q and not job.expired
                assert (await client.post(path + "/answer", json=answer)).status_code == 200
                await job.worker
                assert job.result.status == "completed" and len(job.lookups) == 1

    asyncio.run(scenario())


def test_sweep_multiple_batches_ignores_expired_invalid_records(storage):
    async def scenario():
        async with storage() as s:
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "INSERT INTO store(prefix,key,value,expires_at) "
                    "SELECT 'runs',gen_random_uuid()::text,'{}',now() FROM generate_series(1,101)"
                )
            assert not await runs.restore_runs(s, None)
            assert await s.store.sweep_ttl() >= 101
            assert await s.store.sweep_ttl() == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("outage", [False, True])
def test_expiry_while_queued_does_not_start_model(storage, monkeypatch, outage):
    model = script("호출되면 안 됨")
    use(monkeypatch, model)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with storage() as s:
            with monkeypatch.context() as hold:
                hold.setattr(
                    runs.Run, "_finish_memory_plan", AsyncMock(side_effect=asyncio.Event().wait)
                )
                job = start(s)
                assert await job.wait_saved()
                await job.suspend()
        async with storage() as s:
            capacity = runs.run_capacity()
            slot = capacity.reserve()
            pending = await runs.restore_runs(s, None)
            queued = pending[job.id]
            assert not queued.active
            if outage:
                with monkeypatch.context() as fault:
                    fault.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.02)
                    fault.setattr(s.store, "has_live_run", AsyncMock(side_effect=TimeoutError))
                    capacity.release(slot)
                    await until(lambda: not capacity.full)
                    await expire(s, job.id)
            else:
                await expire(s, job.id)
                capacity.release(slot)
            await queued.worker
            assert not capacity.full
            model.ainvoke.assert_not_awaited()
            await sweep(s, job.id)
            assert not any(await counts(s, job.id))

    asyncio.run(scenario())


@pytest.fixture
def report_engine(storage, monkeypatch):
    # 같은 시험 DB에 다른 실행이 남아 있어도 이 통화들만 관찰한다.
    monkeypatch.setattr(phone, "CALLS", (f"phone_test_{uuid4().hex}",))
    monkeypatch.setattr(deploy_check, "_REPORT_WAIT_SECONDS", 0)
    engine = booking_database()
    try:
        yield engine
    finally:
        engine.dispose()


def test_api_swap_waits_for_durable_phone_report_without_redial(
    storage, report_engine, monkeypatch
):
    client = Mock()
    client.setup = AsyncMock(return_value=(1, 2, 3))
    receipt = Receipt(requestId=uuid4(), status="IN_PROGRESS")
    client.make_phone_call = AsyncMock(return_value=receipt)
    owner = new_scope()

    async def scenario():
        async with storage() as s:
            service = PhoneService(client)
            await service.restore(s.store)
            spec = CallSpec(phone_number="020000000", objective="시험")
            draft = await service.prepare(owner, spec)
            call = service.owned(owner, draft.id)
            deploy_check._wait_for_phone_reports(report_engine)
            await service.decide(call, True)
            before = await s.store.aget(phone.CALLS, str(draft.id))
            with pytest.raises(TimeoutError):
                deploy_check._wait_for_phone_reports(report_engine)
            after = await s.store.aget(phone.CALLS, str(draft.id))
            assert after.updated_at == before.updated_at and after.value == before.value
            report = phone.Report(operationId=draft.id, outcome="ANSWERED", summary="확인")
            loop = asyncio.get_running_loop()
            waits = []

            def receive(seconds):
                assert not waits
                waits.append(seconds)
                write = service._save_report(call, report, "history", None)
                asyncio.run_coroutine_threadsafe(write, loop).result(timeout=5)

            monkeypatch.setattr(deploy_check, "sleep", receive)
            monkeypatch.setattr(deploy_check, "_REPORT_WAIT_SECONDS", 60)
            await asyncio.to_thread(deploy_check._wait_for_phone_reports, report_engine)
            assert waits == [2]
            client.make_phone_call.assert_awaited_once()
            client.get_call_status.assert_not_called()
            await s.store.adelete(phone.CALLS, str(draft.id))

    asyncio.run(scenario())


def test_api_swap_bounds_late_report_grace_and_excludes_inactive_calls(
    storage, report_engine, monkeypatch
):
    namespace = phone.CALLS

    async def scenario():
        async with storage() as s:
            pending = {"approval": {"status": "consumed"}, "report": None}
            key = str(uuid4())

            async def save(**fields):
                await s.store.aput(namespace, key, pending | fields)

            await save(agent=None, error="setup failed")
            deploy_check._wait_for_phone_reports(report_engine)
            await save(agent=1, error="lost acknowledgement")
            with pytest.raises(TimeoutError):
                deploy_check._wait_for_phone_reports(report_engine)
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE store SET updated_at=now()-interval '6 minutes' "
                    "WHERE prefix=%s AND key=%s",
                    (namespace[0], key),
                )
            deploy_check._wait_for_phone_reports(report_engine)
            await save(receipt={"status": "IN_PROGRESS"})
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                    (namespace[0], key),
                )
            deploy_check._wait_for_phone_reports(report_engine)
            await save(receipt={"status": "BUSY"})
            deploy_check._wait_for_phone_reports(report_engine)
            await save(receipt={"status": "COMPLETED"})
            with pytest.raises(TimeoutError):
                deploy_check._wait_for_phone_reports(report_engine)

            # 새로 종료된 통화의 시각은 그대로 두고 검사 시계만 진행한다.
            waits = []
            monkeypatch.setattr(deploy_check, "monotonic", lambda: sum(waits))
            monkeypatch.setattr(deploy_check, "sleep", waits.append)
            monkeypatch.setattr(deploy_check, "_REPORT_WAIT_SECONDS", 60)
            deploy_check._wait_for_phone_reports(report_engine)
            assert sum(waits) == phone.RESULT_GRACE_SECONDS
            # 조회가 전체 기한을 넘기면 종료 보고 유예가 지났어도 교체하지 않는다.
            monkeypatch.setattr(deploy_check, "sleep", lambda seconds: waits.append(61))
            with pytest.raises(TimeoutError):
                deploy_check._wait_for_phone_reports(report_engine)
            await s.store.adelete(namespace, key)

    asyncio.run(scenario())


def test_restored_call_uses_remaining_retention(storage):
    async def scenario():
        owner = new_scope()
        async with storage() as s:
            service = PhoneService(Mock())
            await service.restore(s.store)
            view = await service.prepare(
                owner, CallSpec(phone_number="01000000000", objective="시험")
            )
            async with s.store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE store SET updated_at=now()-interval '1 hour 59 minutes', "
                    "expires_at=now()+interval '1 minute' WHERE prefix='phone_calls' AND key=%s",
                    (str(view.id),),
                )
            await service.restore(s.store)
            timer = service.owned(owner, view.id)._retention
            assert 0 < timer.when() - asyncio.get_running_loop().time() <= 61
            await expire(s, view.id)
            with pytest.raises(HTTPException) as error:
                await service.decide(service.owned(owner, view.id), True)
            assert error.value.status_code == 404 and timer.cancelled()
            service.client.make_phone_call.assert_not_called()
            await sweep(s, view.id)

    asyncio.run(scenario())


def test_crash_after_send_before_expired_restore(storage, tmp_path):
    calls = tmp_path / "calls.jsonl"
    with server(calls, "in_tool") as (client, process, receiver):
        key, path, pending = start_transfer(client)
        decision = {"approval_id": pending["approval_id"], "approve": True}
        assert client.post(path + "/decision", json=decision).status_code == 200
        assert receiver.poll(10) and receiver.recv() == "in_tool"
        kill_server(process)

    async def age():
        async with storage() as s:
            await expire(s, key)

    asyncio.run(age())
    with server(calls) as (client, _, _):
        assert client.get(path).status_code == 404
        assert client.post(path + "/decision", json=decision).status_code == 404
    assert len(calls.read_text().splitlines()) == 1

    async def cleanup():
        async with storage() as s:
            await sweep(s, key)
            assert not any(await counts(s, key))

    asyncio.run(cleanup())
