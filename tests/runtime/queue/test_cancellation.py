"""다른 API의 취소는 해당 티켓의 자식만 중단하고, 정리가 끝난 뒤 반납한다."""

import asyncio
from uuid import uuid4

import psycopg
import pytest

from app.contracts import Scope
from app.runtime.queue.commands import Decision, Done, Request
from app.runtime.queue.pool import WorkerPool
from app.runtime.queue.store import one

from .helpers import database, handlers

pytestmark = pytest.mark.runtime_db


async def submit(queue):
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    run = await queue.direct(scope, Request(name="demo", input_id=uuid4()))
    return scope, run.run_id


def test_cancel_interrupts_blocked_handler_before_lease_renewal(reopen, record_property):
    async def check():
        loop = asyncio.get_running_loop()
        entered = loop.create_future()
        stopped = loop.create_future()

        async def execute(work, access):
            entered.set_result(work.ticket)
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                stopped.set_result(loop.time())
                raise

        async with database(reopen, handlers(execute)) as (a, b):
            scope, run = await submit(b)
            pool = WorkerPool(a, poll_seconds=0.12)
            async with asyncio.timeout(18), asyncio.TaskGroup() as group:
                task = group.create_task(pool.run())
                ticket = await entered
                start = loop.time()
                await b.decide(scope, run, Decision(command_id=uuid4(), action="cancel"))
                ack = loop.time() - start
                interrupted = (await stopped) - start
                while not await b.released(ticket):
                    await asyncio.sleep(0.01)
                released = loop.time() - start
                pool.stop()
                await task
            assert (await b.snapshot(scope, run)).outcome == "cancelled"
            assert not await b.settle(ticket, Done(result_id=uuid4()))
            record_property("cancel_ack_seconds", ack)
            record_property("cancel_interrupt_seconds", interrupted)
            record_property("cancel_release_seconds", released)
            assert interrupted <= released < 3, (ack, interrupted, released)

    asyncio.run(check())


@pytest.mark.parametrize("listening", [True, False])
def test_only_stopped_child_is_interrupted_while_pool_drains(reopen, monkeypatch, listening):
    async def check():
        full, finish = asyncio.Event(), asyncio.Event()
        cleaning, cleaned = asyncio.Event(), asyncio.Event()
        tickets = {}
        interrupted = []

        async def execute(work, access):
            ticket = work.ticket
            tickets[ticket.run_id] = ticket
            if len(tickets) == 8:
                full.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                interrupted.append(ticket)
                cleaning.set()
                async with asyncio.timeout(5):
                    await finish.wait()
                cleaned.set()
                raise
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            target, *peers = [await submit(b) for _ in range(8)]
            scope, run = target
            pool = WorkerPool(a, poll_seconds=30 if listening else 0.05)
            checked = asyncio.Event()
            inspect = a.interrupted
            failed = False

            async def observe(active):
                nonlocal failed
                if not listening and not failed and len(active) == 8:
                    failed = True
                    raise psycopg.OperationalError("lost connection")
                result = await inspect(active)
                if len(active) == 8:
                    checked.set()
                return result

            async def silent(ready):
                ready.set()
                await asyncio.Future()

            monkeypatch.setattr(a, "interrupted", observe)
            if listening:
                # 알림이 와야만 시험 기한 안에 검사한다.
                monkeypatch.setattr(pool, "_STOP_POLL_SECONDS", 30)
            else:
                monkeypatch.setattr(pool, "_listen", silent)
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                task = group.create_task(pool.run())
                await full.wait()
                pool.stop()
                while True:
                    async with b.transaction() as cur:
                        if await one(
                            cur, "SELECT 1 FROM runtime.rt_instance WHERE status='draining'"
                        ):
                            # 실제 취소 없이 같은 Run의 알림만 보내도 실행은 계속된다.
                            await cur.execute("SELECT pg_notify('rt_stop', %s)", (str(run),))
                            break
                    await asyncio.sleep(0.01)
                try:
                    async with asyncio.timeout(3):
                        await checked.wait()
                    assert not interrupted
                    assert failed == (not listening)
                    await b.decide(scope, run, Decision(command_id=uuid4(), action="cancel"))
                    async with asyncio.timeout(3):
                        await cleaning.wait()
                    assert interrupted == [tickets[run]]
                    assert not await b.released(tickets[run])
                    assert not task.done()
                finally:
                    finish.set()
                await task
            assert cleaned.is_set() and interrupted == [tickets[run]]
            assert await b.released(tickets[run])
            assert (await b.snapshot(scope, run)).outcome == "cancelled"
            for who, other in peers:
                assert (await b.snapshot(who, other)).outcome == "succeeded"
                assert await b.released(tickets[other])

    asyncio.run(check())


def test_repeated_stop_does_not_break_cleanup_or_cancel_reused_worker(reopen):
    async def check():
        full, finish = asyncio.Event(), asyncio.Event()
        cleaning, cleanup_allowed = asyncio.Event(), asyncio.Event()
        reused = asyncio.Event()
        tickets = {}
        late = Done(result_id=uuid4())

        async def execute(work, access):
            tickets[work.ticket.run_id] = work.ticket
            if len(tickets) == 8:
                full.set()
            if len(tickets) == 9:
                reused.set()
            try:
                await finish.wait()
            except asyncio.CancelledError:
                cleaning.set()
                async with asyncio.timeout(5):
                    await cleanup_allowed.wait()
                # 중지 후 늦게 정상 반환하는 처리기도 종료 결과를 바꿀 수 없다.
                return late
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            (scope, run), *peers = [await submit(b) for _ in range(8)]
            pool = WorkerPool(a, poll_seconds=0.05)
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                task = group.create_task(pool.run())
                await full.wait()
                other, successor = await submit(b)
                command = Decision(command_id=uuid4(), action="cancel")

                async def repeat():
                    assert await b.decide(scope, run, command) == receipt
                    async with b.transaction() as cur:
                        await cur.execute("SELECT pg_notify('rt_stop', %s)", (str(run),))

                try:
                    receipt = await b.decide(scope, run, command)
                    async with asyncio.timeout(3):
                        await cleaning.wait()
                    await repeat()
                    assert not await b.released(tickets[run])
                    assert (await b.snapshot(other, successor)).state == "ready"
                    cleanup_allowed.set()
                    async with asyncio.timeout(3):
                        await reused.wait()
                    assert tickets[run].worker_id == tickets[successor].worker_id
                    assert await b.released(tickets[run])
                    await repeat()
                    await b.check(tickets[successor])
                finally:
                    cleanup_allowed.set()
                    finish.set()
                    pool.stop()
                await task
            view = await b.snapshot(scope, run)
            assert view.outcome == "cancelled" and view.result_id is None
            assert [e["event"] for e in await b.events(scope, run)] == [
                "accepted",
                "assigned",
                "cancelled",
            ]
            for who, other_run in [*peers, (other, successor)]:
                assert (await b.snapshot(who, other_run)).outcome == "succeeded"
                assert await b.released(tickets[other_run])

    asyncio.run(check())
