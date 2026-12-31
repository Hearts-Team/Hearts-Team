"""두 PostgreSQL 연결에서 선점·진입·결과 저장·반납을 각각 확인한다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from app.contracts import Scope
from app.runtime.queue.commands import (
    Decision,
    Done,
    Failed,
    Next,
    Registry,
    Rejected,
    Request,
    Wait,
)
from app.runtime.queue.store import one

from .helpers import database, handlers

pytestmark = pytest.mark.runtime_db


def actor():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


def request(*after, start_before=None):
    return Request(name="demo", input_id=uuid4(), after=after, start_before=start_before)


async def schedule(queue, scope, *, days=-1):
    return await queue.scheduled(
        scope, request(), uuid4(), datetime.now(UTC) + timedelta(days=days)
    )


async def activate(queue):
    instance = await queue.register()
    await queue.transition(instance, "active")
    return instance


async def finish(queue, ticket, outcome):
    assert await queue.enter(ticket, uuid4())
    assert await queue.settle(ticket, outcome)
    assert await queue.release(ticket)


def test_one_assignment_and_entry_across_instances(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            left, right = await activate(a), await activate(b)
            assert await a.claim(left, 0, uuid4(), reconcile=True) is None
            claims = await asyncio.gather(a.claim(left, 0, uuid4()), b.claim(right, 0, uuid4()))
            assert claims.count(None) == 1
            ticket = claims[0] or claims[1]
            assert (ticket.run_id, ticket.generation) == (run.run_id, 1)
            assert await b.claim(ticket.instance_id, 0, ticket.claim_id, reconcile=True) == ticket
            with pytest.raises(Rejected, match="CLAIM_CONFLICT"):
                await a.claim(ticket.instance_id, 1, ticket.claim_id)
            with pytest.raises(Rejected, match="WORKER_OCCUPIED"):
                await b.claim(ticket.instance_id, 0, uuid4())
            assert not await a.settle(ticket, Failed())
            assert not await b.release(ticket)

            first, second = uuid4(), uuid4()
            entries = await asyncio.gather(a.enter(ticket, first), b.enter(ticket, second))
            assert entries.count(None) == 1
            winner, loser = (first, second) if entries[0] else (second, first)
            assert await a.enter(ticket, winner) is None
            assert await a.enter(ticket, loser, reconcile=True) is None
            _, work = await b.enter(ticket, winner, reconcile=True)
            assert (work.ticket, work.scope, work.task_id) == (ticket, scope, run.task_id)
            await a.check(ticket)
            assert not await a.revoke(ticket)
            assert await b.renew(ticket)
            result = Done(result_id=uuid4())
            assert await a.settle(ticket, result)
            assert not await b.settle(ticket, Failed())
            assert not await a.released(ticket)
            assert await b.release(ticket)
            assert await a.released(ticket)
            assert await a.claim(ticket.instance_id, 0, ticket.claim_id) is None
            assert (await b.snapshot(scope, run.run_id)).result_id == result.result_id
            assert [r["event"] for r in await a.events(scope, run.run_id)] == [
                "accepted",
                "assigned",
                "succeeded",
            ]

    asyncio.run(check())


def test_revoke_reuses_job_with_new_generation_and_fences_late_reports(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            left, right = await activate(a), await activate(b)
            old = await a.claim(left, 0, uuid4())
            assert await b.revoke(old)
            new = await b.claim(right, 1, uuid4())
            assert new.run_id == old.run_id == run.run_id
            assert new.job_id == old.job_id
            assert new.generation == old.generation + 1
            assert await a.claim(left, 0, old.claim_id) is None
            for field, value in [
                ("run_id", uuid4()),
                ("job_id", uuid4()),
                ("generation", old.generation),
                ("kind", "read"),
                ("instance_id", left),
                ("worker_id", 0),
            ]:
                assert await a.enter(new.model_copy(update={field: value}), uuid4()) is None
            assert await b.enter(new, uuid4())
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await a.check(old)
            assert await a.enter(old, uuid4()) is None
            assert not await a.renew(old)
            assert not await a.revoke(old)
            assert not await a.settle(old, Failed())
            assert not await a.release(old)
            assert (await b.snapshot(scope, run.run_id)).state == "busy"
            assert await b.settle(new, Done(result_id=uuid4()))
            assert await b.release(new)
            assert [r["event"] for r in await a.events(scope, run.run_id)] == [
                "accepted",
                "assigned",
                "returned",
                "assigned",
                "succeeded",
            ]

    asyncio.run(check())


def test_enter_and_revoke_are_mutually_exclusive(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            ticket = await a.claim(await activate(a), 0, uuid4())
            entry, revoked = await asyncio.gather(a.enter(ticket, uuid4()), b.revoke(ticket))
            assert (entry is None) == revoked
            assert await b.released(ticket) == revoked
            state = await b.snapshot(scope, run.run_id)
            assert state.state == ("ready" if revoked else "busy")
            if revoked:
                ticket = await a.claim(ticket.instance_id, 0, uuid4())
                assert await a.enter(ticket, uuid4())
            await b.decide(scope, run.run_id, Decision(command_id=uuid4(), action="cancel"))
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await a.check(ticket)
            assert not await a.settle(ticket, Done(result_id=uuid4()))
            assert await a.release(ticket)
            assert (await b.snapshot(scope, run.run_id)).outcome == "cancelled"

    asyncio.run(check())


def test_locked_head_is_skipped_even_for_the_same_user(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            instance = await activate(b)
            first, second = await a.direct(scope, request()), await a.direct(scope, request())
            async with a.transaction() as cur:
                await cur.execute(
                    "SELECT FROM runtime.rt_run WHERE run_id=%s FOR UPDATE", (first.run_id,)
                )
                async with asyncio.timeout(5):
                    assert (await b.claim(instance, 0, uuid4())).run_id == second.run_id
                    assert await b.claim(instance, 1, uuid4()) is None
            assert (await b.claim(instance, 1, uuid4())).run_id == first.run_id

    asyncio.run(check())


def test_expired_blocked_future_and_unregistered_jobs_do_not_take_a_turn(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            instance = await activate(a)
            expired = await a.direct(
                scope, request(start_before=datetime.now(UTC) - timedelta(days=1))
            )
            parent = await a.direct(scope, request())
            child = await a.direct(scope, request(parent.task_id))
            future = await schedule(a, scope, days=1)
            b.registry = Registry(b.registry.lookup("collect@1"))
            incompatible = await activate(b)
            assert await b.claim(incompatible, 0, uuid4()) is None
            ticket = await a.claim(instance, 0, uuid4())
            assert ticket.run_id == parent.run_id
            assert await a.claim(instance, 1, uuid4()) is None
            await finish(a, ticket, Failed())
            assert await a.claim(instance, 0, uuid4()) is None
            assert await b.sweep() == 2
            assert await a.sweep() == 0
            for run, reason in [(expired, "expired"), (parent, "failed"), (child, "blocked")]:
                assert (await b.snapshot(scope, run.run_id)).outcome == reason
            assert (await a.snapshot(scope, future.run_id)).state == "ready"
            async with b.transaction() as cur:
                assert await one(
                    cur, "SELECT turn,dispatch FROM runtime.rt_policy WHERE name='claim'"
                ) == {"turn": 0, "dispatch": 1}

    asyncio.run(check())


@pytest.mark.parametrize("cause", ["expired", "forbidden", "cancelled"])
def test_enter_rechecks_permission_deadline_and_cancellation(reopen, cause):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            instance = await activate(a)
            run = await a.direct(scope, request())
            ticket = await a.claim(instance, 0, uuid4())
            if cause == "expired":
                async with b.transaction() as cur:
                    await cur.execute(
                        "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                        (run.run_id,),
                    )
            elif cause == "forbidden":
                a.registry = handlers(authorize=lambda *_: False)
            else:
                await b.decide(scope, run.run_id, Decision(command_id=uuid4(), action="cancel"))
            assert await a.enter(ticket, uuid4()) is None
            assert not await a.settle(ticket, Done(result_id=uuid4()))
            assert (await b.snapshot(scope, run.run_id)).outcome == cause
            assert await a.release(ticket)

    asyncio.run(check())


def test_lease_expiry_alone_cannot_free_or_commit_an_entered_ticket(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            left, right = await activate(a), await activate(b)
            ticket = await a.claim(left, 0, uuid4())
            assert await a.enter(ticket, uuid4())
            async with b.transaction() as cur:
                await cur.execute(
                    "UPDATE runtime.rt_ticket SET lease_until=clock_timestamp() WHERE claim_id=%s",
                    (ticket.claim_id,),
                )
            assert not await a.renew(ticket)
            assert not await a.settle(ticket, Failed())
            assert not await a.release(ticket)
            assert await b.sweep() == 0
            assert await b.claim(right, 0, uuid4()) is None
            assert (await b.snapshot(scope, run.run_id)).state == "busy"

    asyncio.run(check())


@pytest.mark.parametrize("wait", [False, True], ids=["next", "answer"])
def test_successor_waits_for_return_of_preceding_ticket(reopen, wait):
    async def check():
        async with database(reopen) as (a, b):
            scope, checkpoint = actor(), uuid4()
            run = await a.direct(scope, request())
            dependent = await b.direct(scope, request(run.task_id))
            left, right = await activate(a), await activate(b)
            old = await a.claim(left, 0, uuid4())
            assert await a.enter(old, uuid4())
            choice = None
            if wait:
                choice = uuid4()
                question = Wait(
                    reason="question",
                    checkpoint_id=checkpoint,
                    choices=(choice,),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
                assert await a.settle(old, question)
                snapshot = await b.snapshot(scope, run.run_id)
                assert snapshot.state == "waiting"
                assert await b.claim(right, 0, uuid4()) is None
                answer = Decision(
                    command_id=uuid4(), action="answer", wait_id=snapshot.wait_id, value_id=choice
                )
                await b.decide(scope, run.run_id, answer)
            else:
                assert await a.settle(old, Next(checkpoint_id=checkpoint))
            assert (await b.snapshot(scope, run.run_id)).state == "ready"
            assert await b.claim(right, 0, uuid4()) is None
            assert await a.release(old)
            new = await b.claim(right, 0, uuid4())
            assert new.run_id == old.run_id == run.run_id
            assert new.job_id != old.job_id
            assert new.generation == old.generation + 1
            assert not await a.release(old)
            _, work = await b.enter(new, uuid4())
            assert (work.checkpoint_id, work.value_id) == (checkpoint, choice)
            assert await b.settle(new, Done(result_id=uuid4()))
            assert await b.release(new)
            assert (await a.claim(left, 0, uuid4())).run_id == dependent.run_id

    asyncio.run(check())


def test_instances_share_contested_turns_and_rotate_users(reopen):
    async def check():
        async with database(reopen) as (a, b):
            left, right = await activate(a), await activate(b)
            # 한쪽만 준비된 배정은 경합 차례를 쓰지 않는다.
            await a.direct(actor(), request())
            await finish(a, await a.claim(left, 0, uuid4()), Done(result_id=uuid4()))
            x, y = actor(), actor()
            xs = [await a.direct(x, request()) for _ in range(4)]
            ys = [await b.direct(y, request()) for _ in range(4)]
            bg = [await schedule(b, actor()) for _ in range(2)]
            expected = [xs[0], ys[0], xs[1], bg[0], ys[1], xs[2], ys[2], bg[1]]
            for i, run in enumerate(expected):
                queue, instance = (a, left) if i % 2 == 0 else (b, right)
                ticket = await queue.claim(instance, 0, uuid4())
                assert ticket.run_id == run.run_id
                await finish(queue, ticket, Done(result_id=uuid4()))

    asyncio.run(check())


@pytest.mark.parametrize("background,limit", [(False, 4), (True, 2)])
def test_user_occupancy_limit_spans_accounts_and_instances(reopen, background, limit):
    async def check():
        async with database(reopen) as (a, b):
            left, right = await activate(a), await activate(b)
            scope = actor()
            for _ in range(limit + 1):
                account = scope.model_copy(update={"account_id": uuid4()})
                if background:
                    await schedule(a, account)
                else:
                    await a.direct(account, request())
            for worker in range(limit - 1):
                assert await a.claim(left, worker, uuid4())
            results = await asyncio.gather(
                a.claim(left, limit - 1, uuid4()), b.claim(right, 0, uuid4())
            )
            assert results.count(None) == 1
            other = await schedule(a, actor()) if background else await a.direct(actor(), request())
            assert (await b.claim(right, 1, uuid4())).run_id == other.run_id

    asyncio.run(check())


def test_saturated_background_keeps_two_slots_for_users_until_actual_release(reopen):
    async def check():
        async with database(reopen) as (a, b):
            left, right = await activate(a), await activate(b)
            for _ in range(7):
                await schedule(a, actor())
            for worker in range(6):
                assert await a.claim(left, worker, uuid4())
            assert await b.claim(right, 0, uuid4()) is None
            for _ in range(3):
                await b.direct(actor(), request())
            seventh = await b.claim(right, 0, uuid4())
            assert await b.enter(seventh, uuid4())
            assert await b.settle(seventh, Done(result_id=uuid4()))
            contenders = await asyncio.gather(a.claim(left, 6, uuid4()), b.claim(right, 1, uuid4()))
            assert contenders.count(None) == 1
            assert await a.claim(left, 7, uuid4()) is None
            assert await b.release(seventh)
            assert await a.claim(left, 7, uuid4())

    asyncio.run(check())


def test_resumed_job_behind_32_locked_rows_remains_reachable(reopen):
    async def check():
        async with database(reopen) as (a, b):
            instance = await activate(b)
            scope, choice = actor(), uuid4()
            waiting = await a.direct(scope, request())
            question = Wait(
                reason="question",
                checkpoint_id=uuid4(),
                choices=(choice,),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
            await finish(b, await b.claim(instance, 0, uuid4()), question)
            wait = await a.snapshot(scope, waiting.run_id)
            for _ in range(32):
                await a.direct(actor(), request())
            await a.decide(
                scope,
                waiting.run_id,
                Decision(
                    command_id=uuid4(), action="answer", wait_id=wait.wait_id, value_id=choice
                ),
            )
            async with a.transaction() as cur:
                await cur.execute(
                    "SELECT run_id FROM runtime.rt_run WHERE state='ready' AND run_id<>%s FOR UPDATE",
                    (waiting.run_id,),
                )
                assert len(await cur.fetchall()) == 32
                async with asyncio.timeout(5):
                    assert (await b.claim(instance, 0, uuid4())).run_id == waiting.run_id

    asyncio.run(check())


def test_read_event_result_and_cursor_rollback_and_deduplicate_together(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            instance = await activate(a)
            payload = Request(name="collect", input_id=uuid4())
            run = await a.read(scope, payload, uuid4())
            ticket = await a.claim(instance, 0, uuid4())
            assert ticket.kind == "read"
            assert await a.enter(ticket, uuid4())
            result = Done(result_id=uuid4(), event_id=uuid4(), cursor_id=uuid4())
            collect = a._collect

            async def interrupt(*args):
                assert await collect(*args) == result.result_id
                raise psycopg.OperationalError("after cursor write")

            with monkeypatch.context() as patch:
                patch.setattr(a, "_collect", interrupt)
                with pytest.raises(psycopg.OperationalError, match="after cursor write"):
                    await a.settle(ticket, result)
            async with b.transaction() as cur:
                assert await one(cur, "SELECT * FROM runtime.rt_read") is None
            snapshot = await b.snapshot(scope, run.run_id)
            assert (snapshot.state, snapshot.result_id, snapshot.revision) == ("busy", None, 2)
            assert await a.settle(ticket, result)
            assert await a.release(ticket)

            # 같은 이벤트는 기존 결과를 돌려주고 같은 입력의 다른 이벤트는 충돌한다.
            for event, outcome, expected in [
                (result.event_id, "succeeded", result.result_id),
                (uuid4(), "conflict", None),
            ]:
                again = await b.read(scope, payload, uuid4())
                retry = Done(result_id=uuid4(), event_id=event, cursor_id=uuid4())
                await finish(a, await a.claim(instance, 0, uuid4()), retry)
                snapshot = await b.snapshot(scope, again.run_id)
                assert (snapshot.outcome, snapshot.result_id) == (outcome, expected)
            async with b.transaction() as cur:
                await cur.execute(
                    "SELECT run_id,input_id,event_id,cursor_id,result_id FROM runtime.rt_read"
                )
                assert await cur.fetchall() == [
                    {
                        "run_id": run.run_id,
                        "input_id": payload.input_id,
                        "event_id": result.event_id,
                        "cursor_id": result.cursor_id,
                        "result_id": result.result_id,
                    }
                ]

    asyncio.run(check())


def test_ineligible_reservation_does_not_pull_another_job_ahead(reopen):
    async def check():
        async with database(reopen) as (a, b):
            instance = await activate(a)
            x, y = actor(), actor()
            future = await schedule(b, x, days=1)
            earlier = await schedule(b, y)
            later = await schedule(b, x)
            assert (await a.claim(instance, 0, uuid4())).run_id == earlier.run_id
            assert (await a.claim(instance, 1, uuid4())).run_id == later.run_id
            assert (await b.snapshot(x, future.run_id)).state == "ready"

    asyncio.run(check())
