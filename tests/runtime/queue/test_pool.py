"""실제 풀을 기동한다. 외부 모델·전화는 실행하지 않는다."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from app.contracts import Scope
from app.runtime.queue import jobs, store
from app.runtime.queue.commands import (
    Decision,
    Done,
    JobFailure,
    Next,
    Registry,
    Rejected,
    Request,
    Tool,
    Wait,
)
from app.runtime.queue.pool import WorkerPool
from app.runtime.queue.store import one

from .helpers import database, handlers

pytestmark = pytest.mark.runtime_db


def actor():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


async def submit(queue, scope):
    return await queue.direct(scope, Request(name="demo", input_id=uuid4()))


@asynccontextmanager
async def running(queue):
    pool = WorkerPool(queue, poll_seconds=0.1)
    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        task = group.create_task(pool.run())
        await pool.ready.wait()
        try:
            yield pool
        finally:
            pool.stop()
            await task


async def until(queue, scope, run, state):
    async with asyncio.timeout(10):
        while (view := await queue.snapshot(scope, run.run_id)).state != state:
            await asyncio.sleep(0.01)
        return view


def test_eight_workers_share_no_context_and_accept_controls_while_saturated(reopen, monkeypatch):
    async def check():
        saturated, release = asyncio.Event(), asyncio.Event()
        active, models = [], []
        user = ContextVar("owner", default=None)
        user.set("dispatcher")

        async def model(work, ref):
            assert ref == work.input_id and user.get() == work.scope
            models.append((work.ticket.run_id, work.scope, work.ticket.job_id))
            if len(models) == 8:
                saturated.set()
            try:
                await release.wait()
            finally:
                # 취소가 먼저 전달돼도 자식 정리 중에는 아홉 번째 선점을 금지한다.
                await release.wait()
            return uuid4()

        async def execute(work, access):
            if work.value_id:
                assert work.ticket.kind == "change"
                assert work.operation_id
                claim = await access.start_change()
                assert claim.operation_id == work.operation_id
                return Done(result_id=uuid4())
            assert user.get() is None
            user.set(work.scope)
            active.append(work.ticket)
            return Done(result_id=await access.model(work.input_id))

        async with database(reopen, handlers(execute, model=model)) as (a, b):
            approving = actor()
            pending = await submit(b, approving)
            old = await b.register()
            await b.transition(old, "active")
            ticket = await b.claim(old, 0, uuid4())
            await b.enter(ticket, uuid4())
            option = uuid4()
            assert await b.settle(
                ticket,
                Wait(
                    reason="approval",
                    choices=(option,),
                    checkpoint_id=uuid4(),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            )
            assert await b.release(ticket)
            view = await a.snapshot(approving, pending.run_id)
            runs = [(who, await submit(b, who)) for who in [actor() for _ in range(16)]]
            claims = []
            original = a.claim

            async def trace(*args, **kwargs):
                claims.append(args)
                return await original(*args, **kwargs)

            monkeypatch.setattr(a, "claim", trace)
            async with running(a) as pool:
                try:
                    await saturated.wait()
                    assert len(claims) == 8
                    assert {t.worker_id for t in active} == set(range(8))
                    assert len({t.instance_id for t in active}) == 1
                    assert all(t.instance_id == pool.instance_id for t in active)
                    assert {rid for rid, _, _ in models} == {r.run_id for _, r in runs[:8]}
                    command = Decision(
                        command_id=uuid4(), action="approve", wait_id=view.wait_id, value_id=option
                    )
                    receipt = await b.decide(approving, pending.run_id, command)
                    assert await a.decide(approving, pending.run_id, command) == receipt
                    assert (await b.snapshot(approving, pending.run_id)).state == "ready"
                    who, run = runs[0]
                    await b.decide(who, run.run_id, Decision(command_id=uuid4(), action="cancel"))
                    assert (await b.snapshot(who, run.run_id)).outcome == "cancelled"
                    assert len(claims) == 8
                finally:
                    release.set()
                for who, run in runs[1:]:
                    assert (await until(b, who, run, "ended")).outcome == "succeeded"
                assert (await until(b, approving, pending, "ended")).outcome == "succeeded"
                assert len(active) == len(models) == 16
                assert user.get() == "dispatcher"
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE NOT released")
                assert await one(
                    cur,
                    "SELECT 1 FROM runtime.rt_instance WHERE instance_id=%s AND status='stopped'",
                    (pool.instance_id,),
                )
            assert (await b.snapshot(runs[0][0], runs[0][1].run_id)).outcome == "cancelled"

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["claim", "enter", "settle", "release"])
def test_missing_commit_reply_never_reinvokes_handler(reopen, monkeypatch, stage):
    async def check():
        calls = []

        async def execute(work, access):
            calls.append(work.ticket)
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            who = actor()
            run = await submit(a, who)
            original = getattr(a, stage)
            lost = []

            async def lose_once(*args, **kwargs):
                result = await original(*args, **kwargs)
                if result and not lost:
                    lost.append(True)
                    raise psycopg.OperationalError("lost commit reply")
                return result

            monkeypatch.setattr(a, stage, lose_once)
            async with running(a):
                assert (await until(b, who, run, "ended")).outcome == "succeeded"
            assert len(calls) == len(lost) == 1
            assert await b.released(calls[0])
            assert [e["event"] for e in await b.events(who, run.run_id)] == [
                "accepted",
                "assigned",
                "succeeded",
            ]

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["policy", "assigned"])
def test_stop_during_claim_leaves_uncommitted_job_for_another_pool(reopen, stage):
    async def check():
        calls = []
        start = asyncio.Event()

        async def execute(work, access):
            calls.append(work.ticket)
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            scope = actor()
            run = await submit(b, scope)

            async def candidates():
                await start.wait()
                return [run.run_id]

            a.candidates = candidates
            async with running(a) as first:
                async with b.transaction() as cur:
                    job = await one(cur, "SELECT job_id FROM runtime.rt_run")
                    if stage == "policy":
                        await jobs.policy(cur)
                    else:
                        # 티켓과 배정 차례를 쓴 뒤 마지막 이벤트를 기록할 때 멈춘다.
                        await cur.execute("LOCK TABLE runtime.rt_event IN SHARE MODE")
                    start.set()
                    while not await one(
                        cur,
                        """SELECT 1 FROM pg_locks WHERE NOT granted
                        AND pg_backend_pid() = ANY(pg_blocking_pids(pid))""",
                    ):
                        await asyncio.sleep(0.01)
                    first.stop()

            assert not calls
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_ticket")
                assert not await one(cur, "SELECT 1 FROM runtime.rt_turn")
                assert (await jobs.policy(cur))["dispatch"] == 0
                assert (
                    await one(
                        cur,
                        "SELECT job_id FROM runtime.rt_run WHERE state='ready' AND generation=0",
                    )
                    == job
                )
            assert await b.events(scope, run.run_id) == [{"seq": 1, "event": "accepted"}]
            async with running(b) as second:
                assert (await until(b, scope, run, "ended")).outcome == "succeeded"
            assert len(calls) == 1 and calls[0].instance_id == second.instance_id
            assert calls[0].job_id == job["job_id"]

    asyncio.run(check())


@pytest.mark.parametrize("lost_reply", [False, True])
def test_drain_committed_claim_and_resume_same_run_on_next_boot(reopen, monkeypatch, lost_reply):
    async def check():
        seen = []

        async def execute(work, access):
            seen.append(work.ticket)
            if not work.checkpoint_id:
                return Next(checkpoint_id=uuid4())
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            scope = actor()
            run = await submit(b, scope)
            committed, deliver = asyncio.Event(), asyncio.Event()
            original = a.claim

            async def pause(*args, **kwargs):
                ticket = await original(*args, **kwargs)
                if ticket and not committed.is_set():
                    committed.set()
                    await deliver.wait()
                    if lost_reply:
                        raise psycopg.OperationalError("lost commit reply during shutdown")
                return ticket

            monkeypatch.setattr(a, "claim", pause)
            async with running(a) as first:
                await committed.wait()
                first.stop()
                deliver.set()
            assert len(seen) == 1
            assert (await b.snapshot(scope, run.run_id)).state == "ready"
            assert not await a.claim(first.instance_id, 0, uuid4())
            async with running(b) as second:
                assert (await until(a, scope, run, "ended")).outcome == "succeeded"
            assert len(seen) == 2
            assert first.instance_id != second.instance_id
            assert seen[0].job_id != seen[1].job_id
            assert seen[0].run_id == seen[1].run_id == run.run_id
            assert seen[0].generation < seen[1].generation

    asyncio.run(check())


def test_only_confirmed_failure_is_isolated(reopen):
    async def check():
        async def fail(work, access):
            raise JobFailure()

        async with database(reopen, handlers(fail)) as (a, b):
            scope = actor()
            first = await submit(b, scope)
            async with running(a):
                assert (await until(b, scope, first, "ended")).outcome == "failed"
                second = await submit(b, scope)
                assert (await until(b, scope, second, "ended")).outcome == "failed"

        async def unknown(work, access):
            raise RuntimeError("lost external result")

        async with database(reopen, handlers(unknown)) as (a, b):
            run = await submit(a, scope)
            pool = WorkerPool(a)
            with pytest.raises(ExceptionGroup):
                async with asyncio.timeout(10):
                    await pool.run()
            assert (await b.snapshot(scope, run.run_id)).state == "busy"
            async with b.transaction() as cur:
                assert await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE NOT released")
                assert await one(cur, "SELECT 1 FROM runtime.rt_instance WHERE status='draining'")

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_answer_transaction_and_retry_while_queue_is_full(reopen, monkeypatch, committed):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await submit(a, scope)
            worker = await a.register()
            await a.transition(worker, "active")
            t = await a.claim(worker, 0, uuid4())
            await a.enter(t, uuid4())
            choice = uuid4()
            await a.settle(
                t,
                Wait(
                    reason="question",
                    checkpoint_id=uuid4(),
                    choices=(choice,),
                    expires_at=datetime.now(UTC) + timedelta(minutes=3),
                ),
            )
            await a.release(t)
            before = await b.snapshot(scope, run.run_id)
            for _ in range(32):
                await submit(b, actor())
            answer = Decision(
                command_id=uuid4(), action="answer", wait_id=before.wait_id, value_id=choice
            )
            original = a.transaction

            @asynccontextmanager
            async def interrupted():
                async with original() as cur:
                    yield cur
                    if not committed:
                        raise psycopg.OperationalError("rollback")
                raise psycopg.OperationalError("response lost")

            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", interrupted)
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await a.decide(scope, run.run_id, answer)
            observed = await b.snapshot(scope, run.run_id)
            receipt = await b.status(scope, answer.command_id)
            if committed:
                assert observed.state == "ready" and receipt.seq == before.revision + 1
            else:
                assert observed == before and receipt is None
            confirmed = await b.decide(scope, run.run_id, answer)
            assert confirmed.seq == before.revision + 1
            assert await b.status(actor(), answer.command_id) is None
            assert await b.events(scope, run.run_id, before.revision) == [
                {"seq": confirmed.seq, "event": "answer"}
            ]

    asyncio.run(check())


def test_in_time_model_result_remains_valid_after_the_start_deadline(reopen):
    async def check():
        started, finish = asyncio.Event(), asyncio.Event()
        output = uuid4()

        async def model(work, ref):
            started.set()
            await finish.wait()
            return output

        async def execute(work, access):
            return Done(result_id=await access.model(work.input_id))

        async with database(reopen, handlers(execute, model=model)) as (a, b):
            scope = actor()
            run = await a.direct(
                scope,
                Request(
                    name="demo",
                    input_id=uuid4(),
                    start_before=datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
            async with running(a):
                await started.wait()
                async with b.transaction() as cur:
                    await cur.execute(
                        "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                        (run.run_id,),
                    )
                finish.set()
                assert (await until(b, scope, run, "ended")).result_id == output

    asyncio.run(check())


def test_expired_tool_is_not_started_and_the_same_pool_keeps_serving(reopen):
    async def check():
        entered, send = asyncio.Event(), asyncio.Event()
        started = []

        async def execute(work, access):
            if work.tool:
                entered.set()
                await send.wait()
                started.append(await access.start_tool())
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            scope = actor()
            run = await submit(a, scope)
            node = await a.register()
            await a.transition(node, "active")
            t = await a.claim(node, 0, uuid4())
            await a.enter(t, uuid4())
            option = uuid4()
            await a.settle(
                t,
                Wait(
                    reason="approval",
                    choices=(option,),
                    checkpoint_id=uuid4(),
                    tool=Tool.PHONE,
                    expires_at=datetime.now(UTC) + timedelta(minutes=1),
                ),
            )
            await a.release(t)
            wait = await b.snapshot(scope, run.run_id)
            await b.decide(
                scope,
                run.run_id,
                Decision(
                    command_id=uuid4(), action="approve", wait_id=wait.wait_id, value_id=option
                ),
            )
            async with running(a):
                await entered.wait()
                async with b.transaction() as cur:
                    await cur.execute(
                        "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                        (run.run_id,),
                    )
                    await cur.execute(
                        """
                        UPDATE runtime.rt_wait w SET expires_at=r.start_before FROM runtime.rt_run r
                        WHERE r.run_id=w.run_id AND w.wait_id=%s
                        """,
                        (wait.wait_id,),
                    )
                send.set()
                assert (await until(b, scope, run, "ended")).outcome == "failed"
                second = await submit(b, scope)
                assert (await until(b, scope, second, "ended")).outcome == "succeeded"
            assert not started
            async with b.transaction() as cur:
                assert not await one(
                    cur, "SELECT 1 FROM runtime.rt_resource WHERE started OR closed_at IS NULL"
                )
                assert not await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE NOT released")

    asyncio.run(check())


def test_version_removed_after_claim_is_returned_to_a_compatible_pool(reopen, monkeypatch):
    async def check():
        scope = actor()
        calls = []

        async def execute(work, access):
            calls.append(work.ticket)
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            run = await submit(a, scope)
            claim = a.claim
            dispatched = []

            async def replace_registry(*args, **kwargs):
                ticket = await claim(*args, **kwargs)
                if ticket:
                    dispatched.append(ticket)
                    a.registry = Registry()
                return ticket

            monkeypatch.setattr(a, "claim", replace_registry)
            async with running(a):
                while not dispatched or not await b.released(dispatched[0]):
                    await asyncio.sleep(0.01)
                assert not calls
                assert (await b.snapshot(scope, run.run_id)).state == "ready"
            async with running(b):
                assert (await until(b, scope, run, "ended")).outcome == "succeeded"
            assert len(calls) == 1
            assert calls[0].job_id == dispatched[0].job_id
            assert calls[0].generation > dispatched[0].generation

    asyncio.run(check())


def test_two_live_pools_share_new_resumed_and_returned_jobs_without_notifications(
    reopen, monkeypatch
):
    async def check():
        entered, finish = asyncio.Event(), asyncio.Event()
        tickets = []

        async def execute(work, access):
            tickets.append(work.ticket)
            if len(tickets) == 8:
                entered.set()
            await finish.wait()
            return Done(result_id=uuid4())

        async def miss_notification(cur):
            pass

        async with database(reopen, handlers(execute)) as (a, b):
            b.registry = Registry(replace(a.registry.lookup("demo@1"), version=2))
            first = actor()
            parked = await submit(a, first)
            original = await a.register()
            await a.transition(original, "active")
            waiting = await a.claim(original, 0, uuid4())
            await a.enter(waiting, uuid4())
            choice = uuid4()
            await a.settle(
                waiting,
                Wait(
                    reason="question",
                    checkpoint_id=uuid4(),
                    choices=(choice,),
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
            await a.release(waiting)
            previous = actor()
            returned = await submit(a, previous)
            old = await a.claim(original, 0, uuid4())
            assert await a.revoke(old)
            monkeypatch.setattr(store, "notify", miss_notification)
            monkeypatch.setattr(jobs, "notify", miss_notification)
            async with running(a) as left, running(b) as right:
                try:
                    view = await b.snapshot(first, parked.run_id)
                    answer = Decision(
                        command_id=uuid4(),
                        action="answer",
                        wait_id=view.wait_id,
                        value_id=choice,
                    )
                    # v2 전용 풀은 v1 질문을 소비할 수 없다. 원 버전이 같은 답변을 한 번만 접수한다.
                    with pytest.raises(Rejected, match="UNSUPPORTED_VERSION") as unsupported:
                        await b.decide(first, parked.run_id, answer)
                    assert unsupported.value.status == 503
                    assert (await a.snapshot(first, parked.run_id)).wait_id == view.wait_id
                    receipt = await a.decide(first, parked.run_id, answer)
                    assert await a.decide(first, parked.run_id, answer) == receipt
                    runs = [(first, parked), (previous, returned)]
                    for queue in (a, a, a, b, b, b, b):
                        who = actor()
                        runs.append((who, await submit(queue, who)))
                    await entered.wait()
                    assert len(tickets) == 8
                    assert {t.instance_id for t in tickets} == {left.instance_id, right.instance_id}
                    assert any(
                        t.job_id == old.job_id and t.generation > old.generation for t in tickets
                    )
                    assert any(
                        t.run_id == parked.run_id and t.job_id != waiting.job_id for t in tickets
                    )
                    async with a.transaction() as cur:
                        assert await one(
                            cur, "SELECT count(*) AS n FROM runtime.rt_ticket WHERE NOT released"
                        ) == {"n": 8}
                finally:
                    finish.set()
                for who, run in runs:
                    assert (await until(b, who, run, "ended")).outcome == "succeeded"
            assert len({t.job_id for t in tickets}) == len(tickets) == 9

    asyncio.run(check())
