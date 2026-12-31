"""비정상 중단 시 다른 Worker의 정리와 처리 결과를 모르는 티켓을 구분한다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import Scope
from app.runtime.queue.commands import Done, Request
from app.runtime.queue.pool import WorkerPool
from app.runtime.queue.store import one

from .helpers import database, handlers

pytestmark = pytest.mark.runtime_db


async def submit(queue, scope):
    return await queue.direct(scope, Request(name="demo", input_id=uuid4()))


async def expect_failure(pool):
    with pytest.raises(ExceptionGroup) as error:
        await pool.run()
    return error.value


async def wait_for_draining(queue, instance):
    while True:
        async with queue.transaction() as cur:
            if await one(
                cur,
                "SELECT 1 FROM runtime.rt_instance WHERE instance_id=%s AND status='draining'",
                (instance,),
            ):
                return
        await asyncio.sleep(0.01)


async def assert_held(queue, scope, ticket):
    assert (await queue.snapshot(scope, ticket.run_id)).state == "busy"
    async with queue.transaction() as cur:
        assert await one(
            cur,
            """
            SELECT status, settled, released, entry_id IS NOT NULL AS entered
            FROM runtime.rt_instance JOIN runtime.rt_ticket USING(instance_id)
            WHERE instance_id=%s AND claim_id=%s
            """,
            (ticket.instance_id, ticket.claim_id),
        ) == {"status": "draining", "settled": False, "released": False, "entered": True}


def test_cancelled_worker_stops_dispatch_but_lets_its_peer_finish(reopen):
    async def check():
        both_running, finish = asyncio.Event(), asyncio.Event()
        tickets = {}
        result = Done(result_id=uuid4())

        async def execute(work, access):
            tickets[work.ticket.run_id] = work.ticket
            if len(tickets) == 2:
                both_running.set()
            await finish.wait()
            return result

        async with database(reopen, handlers(execute)) as (a, b):
            scope = Scope(user_id=uuid4(), assistant_id=uuid4())
            first, second = await submit(b, scope), await submit(b, scope)
            pool = WorkerPool(a)
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                run = group.create_task(expect_failure(pool))
                await both_running.wait()
                cancelled, peer = tickets[first.run_id], tickets[second.run_id]
                assert cancelled.worker_id != peer.worker_id
                pool._workers[cancelled.worker_id].cancel()
                await wait_for_draining(b, pool.instance_id)
                pending = await submit(b, scope)
                assert not run.done()
                assert not await b.released(peer)
                finish.set()
                errors = await run
            assert errors.subgroup(
                lambda e: isinstance(e, RuntimeError) and "worker cancelled" in str(e)
            )
            assert errors.subgroup(TimeoutError) is None
            assert await b.released(peer)
            state = await b.snapshot(scope, second.run_id)
            assert (state.outcome, state.result_id) == ("succeeded", result.result_id)
            await assert_held(b, scope, cancelled)
            assert set(tickets) == {first.run_id, second.run_id}
            assert (await b.snapshot(scope, pending.run_id)).state == "ready"
            assert await b.claim(pool.instance_id, peer.worker_id, uuid4()) is None

    asyncio.run(check())


def test_drain_timeout_leaves_entered_ticket_unavailable_to_a_new_instance(reopen):
    async def check():
        loop = asyncio.get_running_loop()
        entered = loop.create_future()
        cancelled = asyncio.Event()

        async def execute(work, access):
            entered.set_result(work.ticket)
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with database(reopen, handlers(execute)) as (a, b):
            scope = Scope(user_id=uuid4(), assistant_id=uuid4())
            pending = await submit(b, scope)
            pool = WorkerPool(a, drain_seconds=0.1)
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                run = group.create_task(expect_failure(pool))
                ticket = await entered
                assert ticket.run_id == pending.run_id
                deadline = loop.time() + pool.drain_seconds
                pool.stop()
                errors = await run
                assert loop.time() >= deadline
            assert errors.subgroup(TimeoutError)
            assert cancelled.is_set()
            await assert_held(b, scope, ticket)
            replacement = await b.register()
            await b.transition(replacement, "active")
            assert await b.claim(replacement, 0, uuid4()) is None
            # 새 기동의 배정 자체는 가능하다.
            fresh = await submit(b, scope)
            assert (await b.claim(replacement, 0, uuid4())).run_id == fresh.run_id
            await assert_held(b, scope, ticket)

    asyncio.run(check())
