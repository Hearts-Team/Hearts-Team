"""일회용 DB에서 종료 도중의 선점과 연결 단절을 서로 다른 배정기로 확인한다."""

import asyncio
import socket
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from app.runtime import peer
from app.runtime.queue.commands import Done
from app.runtime.queue.jobs import JobQueue, policy
from app.runtime.queue.store import one

from ..api_helpers import shared_client, wait_for_run, web
from ..run_helpers import DATABASE, script, until, use
from ..test_playground_queue import assert_completed_turns, begin, request, turns
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from .helpers import database
from .test_cluster import dispatcher
from .test_cluster import owner as owner
from .test_jobs import activate, actor, finish
from .test_pool import submit

pytestmark = pytest.mark.runtime_db


@pytest.mark.parametrize("shared", [True, False])
def test_peer_requires_shared_mode_and_database(monkeypatch, shared):
    if shared:
        monkeypatch.setenv("PLAYGROUND_MODE", "shared")
        monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    else:
        monkeypatch.delenv("PLAYGROUND_MODE", raising=False)
        monkeypatch.setenv("RUNTIME_DATABASE_URL", "postgresql://unused")
    with pytest.raises(RuntimeError, match="공유 모드와 Runtime PostgreSQL"):
        asyncio.run(peer.run())


def test_owner_checks_peer_registration_and_instance_state(owner, postgres, proxy, monkeypatch):
    portal, cluster, _ = owner
    jobs = cluster.turns._jobs
    client = peer.PeerJobs(jobs.pool, cluster.directory)
    for invalid in (peer.REGISTER.replace(b"register 1 ", b"register 2 "), b"register 1 other@1\n"):
        with monkeypatch.context() as patch:
            patch.setattr(peer, "REGISTER", invalid)
            with pytest.raises(RuntimeError, match="확인 응답"):
                portal.call(client.register)
    assert postgres.execute("SELECT instance_id FROM runtime.rt_instance").fetchall() == [
        (cluster.turns._workers.instance_id,)
    ]

    model = script("처리 완료")
    use(monkeypatch, model)
    with shared_client(proxy) as api:
        api.headers.update(web())
        with monkeypatch.context() as gate:
            gate.setattr(jobs, "candidates", AsyncMock(return_value=[]))
            path = begin(api, request())
            portal.call(until, cluster.ready)
            (run_id,) = postgres.execute("SELECT run_id FROM runtime.rt_run").fetchone()
            instance = portal.call(client.register)
            # 준비 조회는 가능하더라도 기동 중이거나 종료 중이면 새 선점은 금지한다.
            assert portal.call(client.eligible) == [run_id]
            assert portal.call(client.claim, instance, 0, uuid4()) is None
            portal.call(jobs.transition, instance, "active")
            assert portal.call(client.eligible) == [run_id]
            portal.call(jobs.transition, instance, "draining")
            assert portal.call(client.eligible) == [run_id]
            assert portal.call(client.claim, instance, 0, uuid4()) is None
            portal.call(jobs.transition, instance, "stopped")
            for invalid_id in (instance, cluster.turns._workers.instance_id, uuid4()):
                client.instance = invalid_id
                with pytest.raises(RuntimeError, match="확인 응답"):
                    portal.call(client.eligible)
            assert not postgres.execute("SELECT 1 FROM runtime.rt_ticket").fetchall()
            model.ainvoke.assert_not_awaited()
            with portal.wrap_async_context_manager(dispatcher(cluster.directory)) as active:
                wait_for_run(api, path, "completed", timeout=10)
            model.ainvoke.assert_awaited_once()
            assert postgres.execute(
                "SELECT instance_id, run_id, released FROM runtime.rt_ticket"
            ).fetchall() == [(active.instance_id, run_id, True)]


async def waiting_pid(cur, *, blocker=None, waiter=None):
    # 잠금을 실제로 기다리는 시점을 확인한 뒤에만 종료 또는 연결 단절을 일으킨다.
    async with asyncio.timeout(4):
        while not (
            row := await one(
                cur,
                """SELECT pid FROM pg_locks WHERE NOT granted
                AND coalesce(%s::int, pg_backend_pid()) = ANY(pg_blocking_pids(pid))
                AND pid = coalesce(%s::int, pid)""",
                (blocker, waiter),
            )
        ):
            await asyncio.sleep(0.01)
        return row["pid"]


def test_stopping_peer_rolls_back_assignment_while_owner_is_waiting(
    owner, postgres, proxy, monkeypatch
):
    portal, cluster, _ = owner
    jobs = cluster.turns._jobs
    waiting, resume = asyncio.Event(), asyncio.Event()
    model, body = script("처리 완료"), request()
    use(monkeypatch, model)

    async def candidates():
        waiting.set()
        await resume.wait()
        return await cluster.candidates()

    async def compete():
        await until(cluster.ready)
        async with asyncio.timeout(20), AsyncExitStack() as stack:
            async with jobs.transaction() as cur:
                original = await one(cur, "SELECT job_id FROM runtime.rt_run WHERE state='ready'")
                # 추가 배정기가 티켓을 쓴 뒤 배정 이벤트를 기록할 때 멈춘다.
                await cur.execute("LOCK TABLE runtime.rt_event IN SHARE MODE")
                other = await stack.enter_async_context(dispatcher(cluster.directory))
                blocked = await waiting_pid(cur)
                resume.set()
                await waiting_pid(cur, blocker=blocked)
                model.ainvoke.assert_not_awaited()
                other.stop()
        return original["job_id"]

    monkeypatch.setattr(jobs, "candidates", candidates)
    with shared_client(proxy) as client:
        client.headers.update(web())
        try:
            portal.call(asyncio.wait_for, waiting.wait(), 5)
            path = begin(client, body)
            job_id = portal.call(compete)
        finally:
            portal.call(resume.set)
        assert wait_for_run(client, path, "completed", timeout=10)["message"] == "처리 완료"
    portal.call(until, lambda: all(row["released"] for row in turns(postgres)))
    assert_completed_turns(postgres, body, 1)
    model.ainvoke.assert_awaited_once()
    assert postgres.execute(
        "SELECT instance_id, job_id, generation, dispatch FROM runtime.rt_ticket"
    ).fetchall() == [(cluster.turns._workers.instance_id, job_id, 1, 1)]


def test_lost_claim_connection_preserves_held_tickets_and_allows_one_reassignment(reopen):
    async def check():
        async with (
            database(reopen) as (a, _),
            AsyncConnectionPool(
                DATABASE, min_size=1, max_size=1, open=False, kwargs={"autocommit": True}
            ) as pool,
            asyncio.timeout(20),
        ):
            b = JobQueue(pool, a.registry)
            first, second = await activate(a), await activate(b)
            left, right, pending = [await submit(a, actor()) for _ in range(3)]
            active = await a.claim(first, 0, uuid4(), eligible=[left.run_id])
            held = await b.claim(second, 0, uuid4(), eligible=[right.run_id])
            assert await a.enter(active, uuid4())
            assert await b.enter(held, uuid4())

            # 한 연결만 가진 B의 선점이 A의 잠금에 막혔을 때 그 소켓만 끊는다.
            async with pool.connection() as conn:
                pid = conn.info.backend_pid
            claim = uuid4()
            async with a.transaction() as cur:
                await policy(cur)
                task = asyncio.create_task(b.claim(second, 1, claim, eligible=[pending.run_id]))
                try:
                    await waiting_pid(cur, waiter=pid)
                    with socket.fromfd(conn.fileno(), socket.AF_INET, socket.SOCK_STREAM) as client:
                        client.shutdown(socket.SHUT_RDWR)
                    with pytest.raises(psycopg.OperationalError):
                        await task
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

            assert await a.enter(active, uuid4()) is None
            assert await a.renew(active)
            assert await a.settle(active, Done(result_id=uuid4()))
            assert await a.release(active)
            assert not await a.released(held)
            assert not await a.claim(first, 0, uuid4(), eligible=[right.run_id])
            assert await b.claim(second, 1, claim, reconcile=True) is None
            assert await b.claim(second, 0, held.claim_id, reconcile=True) == held
            assert await b.enter(held, uuid4()) is None
            winner = await a.claim(first, 0, uuid4(), eligible=[pending.run_id])
            assert winner.run_id == pending.run_id and winner.generation == 1
            assert not await b.claim(second, 1, uuid4(), eligible=[pending.run_id])
            await finish(a, winner, Done(result_id=uuid4()))
            assert await b.renew(held)
            assert await b.settle(held, Done(result_id=uuid4()))
            assert await b.release(held)
            async with a.transaction() as cur:
                await cur.execute(
                    """SELECT claim_id, entry_id, settled, released FROM runtime.rt_ticket
                    ORDER BY dispatch"""
                )
                rows = await cur.fetchall()
                assert [row["claim_id"] for row in rows] == [
                    active.claim_id,
                    held.claim_id,
                    winner.claim_id,
                ]
                assert all(row["entry_id"] and row["settled"] and row["released"] for row in rows)

    asyncio.run(check())
