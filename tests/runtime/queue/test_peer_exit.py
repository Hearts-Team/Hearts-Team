"""추가 배정기만 실제로 종료한다. 원 실행부와 일회용 PostgreSQL은 계속 동작한다."""

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.runtime import runs
from app.runtime.queue.commands import Rejected, Ticket

from ..api_helpers import shared_client, wait_for_run, web
from ..run_helpers import DATABASE, script, until, use
from ..test_playground_queue import begin, pending_input, request
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from .test_cluster import owner as owner
from .test_recovery import expire

pytestmark = pytest.mark.runtime_db


@contextmanager
def dispatcher(owner, postgres):
    portal, cluster, _ = owner
    env = {
        "PATH": os.environ["PATH"],
        "HEARTS_RUNTIME_DIR": str(cluster.directory),
        "RUNTIME_DATABASE_URL": DATABASE,
        "PLAYGROUND_MODE": "shared",
    }
    process = subprocess.Popen([sys.executable, "-m", "app.runtime.peer"], env=env)

    async def started():
        async with asyncio.timeout(25):
            while process.poll() is None:
                row = postgres.execute(
                    """SELECT instance_id FROM runtime.rt_instance
                    WHERE status='active' AND instance_id<>%s""",
                    (cluster.turns._workers.instance_id,),
                ).fetchone()
                if row:
                    return row[0]
                await asyncio.sleep(0.05)
        pytest.fail("배정기 기동 실패")

    try:
        instance = portal.call(started)
        assert cluster.peers[instance].pid == process.pid
        yield process, instance
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(10)


def status(postgres, instance):
    return postgres.execute(
        """SELECT i.status,i.exit_proof,t.entry_id IS NOT NULL,t.released
        FROM runtime.rt_instance i JOIN runtime.rt_ticket t USING(instance_id)
        WHERE instance_id=%s ORDER BY dispatch DESC LIMIT 1""",
        (instance,),
    ).fetchone()


def test_normal_peer_shutdown_keeps_stopped_without_exit_proof(owner, postgres):
    portal, cluster, _ = owner
    with dispatcher(owner, postgres) as (process, instance):
        # 기동 확인용 소켓은 이미 닫혔지만 프로세스는 살아 있다.
        assert not cluster.peers[instance].finished()
        process.terminate()
        assert process.wait(15) == 0
        portal.call(until, lambda: instance not in cluster.peers)
        assert postgres.execute(
            "SELECT status, exit_proof FROM runtime.rt_instance WHERE instance_id=%s", (instance,)
        ).fetchone() == ("stopped", None)


def test_competing_exit_proof_is_preserved_without_repeated_registration(
    owner, postgres, monkeypatch
):
    portal, cluster, _ = owner
    jobs = cluster.turns._jobs
    confirm, other, attempts = jobs.confirm_exit, uuid4(), []

    async def compete(instance, proof):
        attempts.append(proof)
        await confirm(instance, other)
        await confirm(instance, proof)

    monkeypatch.setattr(jobs, "confirm_exit", compete)
    with dispatcher(owner, postgres) as (process, instance):
        process.kill()
        process.wait(10)
        portal.call(until, lambda: instance not in cluster.peers)
        assert len(attempts) == 1 and attempts[0] != other
        assert postgres.execute(
            "SELECT status, exit_proof FROM runtime.rt_instance WHERE instance_id=%s", (instance,)
        ).fetchone() == ("stopped", other)


def test_exit_during_validation_keeps_one_original_job_until_lease_expires(
    owner, postgres, proxy, monkeypatch
):
    portal, cluster, _ = owner
    jobs = cluster.turns._jobs
    validate, confirm = cluster._validate, jobs.confirm_exit
    validating, proofs = [], []
    resume = asyncio.Event()
    model = script("처리 완료")
    use(monkeypatch, model)

    async def delay(call):
        reply = await validate(call)
        if isinstance(reply, Ticket):
            validating.append(reply)
            await resume.wait()
        return reply

    async def retry(instance, proof):
        proofs.append((instance, proof))
        if len(proofs) == 1:
            raise Rejected(503, "EXIT_UNCONFIRMED")
        if await confirm(instance, proof):
            # 커밋 응답도 유실한다. 같은 증거 재조회만 새 쓰기 없이 끝난다.
            raise Rejected(503, "EXIT_UNCONFIRMED")

    monkeypatch.setattr(cluster, "_validate", delay)
    monkeypatch.setattr(jobs, "confirm_exit", retry)
    with shared_client(proxy) as client, dispatcher(owner, postgres) as (process, instance):
        client.headers.update(web())
        with monkeypatch.context() as gate:
            gate.setattr(jobs, "candidates", AsyncMock(return_value=[]))
            path = begin(client, request())
            try:
                portal.call(until, lambda: bool(validating))
                process.kill()
                process.wait(10)
                portal.call(until, lambda: cluster.peers[instance].exited)
                assert status(postgres, instance) == ("active", None, False, False)
            finally:
                portal.call(resume.set)
            portal.call(until, lambda: instance not in cluster.peers)
            assert len(proofs) == 3 and len(set(proofs)) == 1
            assert status(postgres, instance) == ("stopped", proofs[0][1], False, False)
            model.ainvoke.assert_not_awaited()
        (ticket,) = validating
        portal.call(expire, jobs, ticket)
        wait_for_run(client, path, "completed", timeout=10)
        assert status(postgres, instance)[3]
        assert postgres.execute(
            """SELECT instance_id,job_id,generation FROM runtime.rt_ticket
            WHERE run_id=%s ORDER BY dispatch""",
            (ticket.run_id,),
        ).fetchall() == [
            (instance, ticket.job_id, ticket.generation),
            (cluster.turns._workers.instance_id, ticket.job_id, ticket.generation + 1),
        ]
        model.ainvoke.assert_awaited_once()


def test_peer_exit_waits_for_owner_cleanup_and_never_repeats_approved_effect(
    owner, postgres, proxy, monkeypatch
):
    portal, cluster, _ = owner
    jobs, workers = cluster.turns._jobs, cluster.turns._workers
    monkeypatch.setattr(jobs, "candidates", AsyncMock(return_value=[]))
    with shared_client(proxy) as client, dispatcher(owner, postgres) as (process, instance):
        client.headers.update(web())
        _, decision, data, _, bank = pending_input(client, request(), monkeypatch, "approve")
        portal.call(until, lambda: status(postgres, instance)[3])
        bank.block = True
        execute = workers._execute
        finishing = []
        finish = asyncio.Event()

        async def cleanup(ticket):
            try:
                await execute(ticket)
            finally:
                finishing.append(ticket)
                await finish.wait()

        monkeypatch.setattr(workers, "_execute", cleanup)
        try:
            assert client.post(decision, json=data).status_code == 200
            portal.call(until, lambda: bool(bank.sent))
            process.kill()
            process.wait(10)
            portal.call(until, lambda: finishing and cluster.peers[instance].exited)
            (ticket,) = finishing
            portal.call(expire, jobs, ticket)
            assert portal.call(jobs.recover) == 0
            assert status(postgres, instance) == ("active", None, True, False)
        finally:
            portal.call(finish.set)
        portal.call(until, lambda: status(postgres, instance)[3])
        state, proof, entered, released = status(postgres, instance)
        assert state == "stopped" and proof and entered and released
        assert portal.call(jobs.recover) == 0
        assert len(bank.sent) == 1
        assert postgres.execute("SELECT count(*) FROM runtime.rt_ticket").fetchone() == (2,)


def test_published_result_survives_peer_exit_during_terminal_cleanup(
    owner, postgres, proxy, monkeypatch
):
    portal, cluster, live = owner
    jobs = cluster.turns._jobs
    monkeypatch.setattr(jobs, "candidates", AsyncMock(return_value=[]))
    model = script("처리 완료")
    use(monkeypatch, model)
    cleanup = runs._cleanup
    started, finish = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await finish.wait()
        await cleanup(*args, **kwargs)

    monkeypatch.setattr(runs, "_cleanup", delayed)
    with shared_client(proxy) as client, dispatcher(owner, postgres) as (process, instance):
        client.headers.update(web())
        peer = cluster.peers[instance]
        try:
            path = begin(client, request())
            portal.call(until, started.is_set)
            view = wait_for_run(client, path, "completed")
            run = live[UUID(view["run_id"])]
            ticket = run._end_lease.work.ticket
            assert ticket.instance_id == instance
            process.kill()
            process.wait(10)
            portal.call(until, lambda: peer.exited)
            portal.call(expire, jobs, ticket)
            assert portal.call(jobs.recover) == 0
            assert status(postgres, instance) == ("active", None, True, False)
        finally:
            portal.call(finish.set)
        portal.call(until, lambda: status(postgres, instance)[3] and run.worker.done())
        assert run._commit.done()
        assert client.get(path).raise_for_status().json() == view
        model.ainvoke.assert_awaited_once()
