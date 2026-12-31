"""묶음 중지와 목표 교체의 저장 경계, 이전 실행과 승인에 대한 격리를 검증한다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts.interfaces import ExecutionClaim
from app.memory.idempotency import PersistentOperationStore
from app.runtime.queue.commands import Decision, Done, Rejected, Tool, Wait
from app.runtime.queue.control import Stopped, Target, cancel, revise
from app.runtime.queue.resources import close_tool, start_change, start_tool
from app.runtime.queue.store import Receipt, one

from .helpers import database, handlers
from .test_jobs import activate, actor, finish, request
from .test_pool import running, until
from .test_resources import deadline, prepare
from .test_store import interrupt_write
from .test_transactions import overlap

pytestmark = pytest.mark.runtime_db


def target(run_id, version=1):
    return Target(run_id=run_id, goal_version=version)


def test_cancel_validates_the_entire_fixed_list_before_any_stop(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            other = scope.model_copy(update={"account_id": uuid4()})
            first, second, outside = [
                target((await a.direct(who, request())).run_id) for who in (scope, scope, other)
            ]
            key = uuid4()
            for targets, status in [
                ((), 422),
                ((first, first), 422),
                (tuple(target(uuid4()) for _ in range(101)), 422),
                ((first, outside), 404),
                ((first, target(second.run_id, 2)), 409),
            ]:
                with pytest.raises(Rejected) as error:
                    await cancel(a, scope, key, targets)
                assert error.value.status == status
            for who, item in ((scope, first), (scope, second), (other, outside)):
                assert (await b.snapshot(who, item.run_id)).state == "ready"
            assert (await cancel(b, scope, key, (first,)))[0].stopped
            with pytest.raises(Rejected) as conflict:
                await cancel(a, scope, key, (first, second))
            assert conflict.value.status == 409
            assert (await b.snapshot(scope, second.run_id)).state == "ready"

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-reply"])
def test_batch_stop_replays_the_same_decisions_even_with_a_finished_run(
    reopen, monkeypatch, committed
):
    async def check():
        async with database(reopen) as (a, b):
            scope, key = actor(), uuid4()
            ended = await a.direct(scope, request())
            await finish(a, await a.claim(await activate(a), 0, uuid4()), Done(result_id=uuid4()))
            saved = await b.snapshot(scope, ended.run_id)
            ready = [target((await a.direct(scope, request())).run_id) for _ in range(2)]
            targets = (*ready, target(ended.run_id))
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected) as error:
                    await cancel(a, scope, key, targets)
                assert error.value.status == 503
            for item in ready:
                view = await b.snapshot(scope, item.run_id)
                assert view.state == ("ended" if committed else "ready")
            first, replay = await asyncio.gather(
                cancel(a, scope, key, targets), cancel(b, scope, key, targets[::-1])
            )
            assert (
                first
                == replay
                == tuple(
                    Stopped(
                        run_id=item.run_id,
                        goal_version=1,
                        stopped=item in ready,
                        seq=2 if item in ready else saved.revision,
                    )
                    for item in sorted(targets, key=lambda t: t.run_id)
                )
            )
            again = await cancel(a, scope, uuid4(), targets)
            assert not any(row.stopped for row in again)
            assert await b.snapshot(scope, ended.run_id) == saved
            for item in ready:
                assert await b.events(scope, item.run_id, after=1) == [
                    {"seq": 2, "event": "cancelled"}
                ]

    asyncio.run(check())


def test_batch_stop_only_interrupts_selected_children_of_one_owner(reopen):
    async def check():
        scope = actor()
        entered, finish_peer, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        tickets, interrupted = {}, set()

        async def execute(work, access):
            tickets[work.ticket.run_id] = work.ticket
            if len(tickets) == 3:
                entered.set()
            try:
                await finish_peer.wait()
            except asyncio.CancelledError:
                interrupted.add(work.ticket.run_id)
                if len(interrupted) == 2:
                    stopped.set()
                raise
            return Done(result_id=uuid4())

        async with database(reopen, handlers(execute)) as (a, b):
            first, second, peer = [await a.direct(scope, request()) for _ in range(3)]
            async with running(a):
                try:
                    await entered.wait()
                    targets = (target(first.run_id), target(second.run_id))
                    result = await cancel(b, scope, uuid4(), targets)
                    assert len(result) == 2 and all(row.stopped for row in result)
                    async with asyncio.timeout(3):
                        await stopped.wait()
                    assert interrupted == {first.run_id, second.run_id}
                    await b.check(tickets[peer.run_id])
                finally:
                    finish_peer.set()
                assert (await until(b, scope, peer, "ended")).outcome == "succeeded"
            for run in (first, second):
                assert (await b.snapshot(scope, run.run_id)).outcome == "cancelled"
                assert await b.released(tickets[run.run_id])

    asyncio.run(check())


async def approval(queue, scope, instance, body):
    run = await queue.direct(scope, body)
    choice = uuid4()
    wait = Wait(reason="approval", choices=(choice,), checkpoint_id=uuid4(), expires_at=deadline())
    await finish(queue, await queue.claim(instance, 0, uuid4()), wait)
    snapshot = await queue.snapshot(scope, run.run_id)
    return run, Decision(
        command_id=uuid4(), action="approve", wait_id=snapshot.wait_id, value_id=choice
    )


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-reply"])
def test_revision_invalidates_approval_and_creates_one_fresh_run_atomically(
    reopen, monkeypatch, committed
):
    async def check():
        async with database(reopen) as (a, b):
            node, scope, cutoff = await activate(a), actor(), deadline()
            run, old = await approval(a, scope, node, request(start_before=cutoff))
            # 최초 진입 이후 시간이 흐른 상태. 승인 카드에는 여전히 답할 수 있다.
            async with a.transaction() as cur:
                await cur.execute(
                    """UPDATE runtime.rt_task SET request=jsonb_set(request,'{start_before}',
                    to_jsonb(clock_timestamp()-interval '1 second')) WHERE task_id=%s""",
                    (run.task_id,),
                )
            key, new_input = uuid4(), uuid4()
            args = (scope, run.run_id, key, new_input)
            before = await b.snapshot(scope, run.run_id)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected) as error:
                    await revise(a, *args)
                assert error.value.status == 503
            observed = await b.snapshot(scope, run.run_id)
            if committed:
                assert observed.outcome == "superseded" and observed.replaced_by
            else:
                assert observed == before and observed.wait_id == old.wait_id
                async with b.transaction() as cur:
                    assert await one(cur, "SELECT count(*) AS n FROM runtime.rt_run") == {"n": 1}
            new = await revise(b, *args)
            assert await revise(a, *args) == new
            assert new.run_id != run.run_id and new.task_id != run.task_id
            superseded = await a.snapshot(scope, run.run_id)
            assert superseded.outcome == "superseded" and superseded.wait_id is None
            assert superseded.replaced_by == new.run_id
            current = await b.snapshot(scope, new.run_id)
            assert (current.goal_version, current.replaces) == (2, run.run_id)
            with pytest.raises(Rejected) as stale:
                await a.decide(scope, run.run_id, old)
            assert stale.value.status == 409
            with pytest.raises(Rejected) as conflict:
                await revise(a, scope, run.run_id, key, uuid4())
            assert conflict.value.status == 409
            async with b.transaction() as cur:
                fresh = await one(
                    cur,
                    """
                    SELECT start_before,origin FROM runtime.rt_run WHERE run_id=%s
                    """,
                    (new.run_id,),
                )
            # 원 요청은 승인 카드 발급 전에 이미 첫 진입을 마쳤다.
            assert fresh == {"start_before": None, "origin": run.run_id}
            ticket = await b.claim(node, 0, uuid4())
            assert ticket.run_id == new.run_id and ticket.kind == "think"
            _, work = await b.enter(ticket, uuid4())
            assert work.input_id == new_input
            assert work.value_id is work.checkpoint_id is work.operation_id is None
            assert not await a.claim(node, 1, uuid4())

    asyncio.run(check())


@pytest.mark.parametrize("edit_first", [False, True], ids=["start-first", "edit-first"])
def test_revision_and_first_change_start_are_mutually_exclusive(reopen, monkeypatch, edit_first):
    async def check():
        async with database(reopen) as (a, b):
            node, scope = await activate(a), actor()
            run, decision = await approval(a, scope, node, request())
            receipt = await b.decide(scope, run.run_id, decision)
            ticket = await a.claim(node, 0, uuid4())
            _, work = await a.enter(ticket, uuid4())
            edit = revise(a, scope, run.run_id, uuid4(), uuid4())
            start = start_change(b, ticket)
            if edit_first:
                revised, started = await overlap(monkeypatch, a, b, edit, start)
                assert isinstance(revised, Receipt)
                assert isinstance(started, Rejected)
                assert not await b.claim(node, 1, uuid4())
                assert await b.release(ticket)
                assert (await b.claim(node, 1, uuid4())).run_id == revised.run_id
            else:
                started, revised = await overlap(monkeypatch, b, a, start, edit)
                assert isinstance(started, ExecutionClaim)
                assert started.operation_id == work.operation_id
                assert isinstance(revised, Rejected) and revised.status == 409
                assert (await b.snapshot(scope, run.run_id)).replaced_by is None
                await a.check(ticket)
                assert not await a.claim(node, 1, uuid4())
            assert await b.status(scope, decision.command_id) == receipt

    asyncio.run(check())


def test_revision_keeps_original_run_when_memory_already_claimed_the_action(reopen):
    async def check():
        async with database(reopen) as (a, b):
            node, scope = await activate(a), actor()
            run, decision = await approval(a, scope, node, request())
            await a.decide(scope, run.run_id, decision)
            ticket = await a.claim(node, 0, uuid4())
            spec, work = await a.enter(ticket, uuid4())
            action = spec.action(scope, work.task_id, work.operation_id, work.value_id)
            # Runtime의 started_by가 비어 있어도 다른 경로의 원 실행권이 이미 확정됐다.
            store = PersistentOperationStore(b.pool)
            assert isinstance(await store.try_claim(action), ExecutionClaim)
            before = await b.snapshot(scope, run.run_id)
            with pytest.raises(Rejected, match="GOAL_LOCKED"):
                await revise(a, scope, run.run_id, uuid4(), uuid4())
            assert await b.snapshot(scope, run.run_id) == before
            assert await store.lookup(action) == "in_progress"
            async with b.transaction() as cur:
                assert await one(cur, "SELECT count(*) AS n FROM runtime.rt_run") == {"n": 1}

    asyncio.run(check())


def test_latest_revision_waits_for_first_worker_and_browser_cleanup(reopen):
    async def check():
        async with database(reopen) as (a, b):
            node, scope = await activate(a), actor()
            run = await prepare(a, node, scope, Tool.BROWSER)
            ticket = await a.claim(node, 0, uuid4())
            assert await a.enter(ticket, uuid4())
            call = await start_tool(a, ticket)
            first_edit = (scope, run, uuid4(), uuid4())
            second = await revise(b, *first_edit)
            third = await revise(b, scope, second.run_id, uuid4(), uuid4())
            assert (await b.snapshot(scope, third.run_id)).goal_version == 3
            assert await revise(a, *first_edit) == second
            with pytest.raises(Rejected) as stale:
                await revise(a, scope, run, uuid4(), uuid4())
            assert stale.value.status == 409
            assert not (await cancel(a, scope, uuid4(), (target(run),)))[0].stopped
            assert (await b.snapshot(scope, third.run_id)).state == "ready"
            assert not await a.settle(ticket, Done(result_id=uuid4()))
            assert not await b.claim(node, 1, uuid4())
            peer = await b.direct(scope, request())
            other = await b.claim(node, 1, uuid4())
            assert other.run_id == peer.run_id
            await finish(b, other, Done(result_id=uuid4()))
            assert await a.release(ticket)
            assert not await b.claim(node, 1, uuid4())
            assert await close_tool(a, scope, Tool.BROWSER, call, uuid4())
            fresh = await b.claim(node, 1, uuid4())
            assert fresh.run_id == third.run_id

    asyncio.run(check())


def test_invalid_or_expired_revision_does_not_close_the_original_wait(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            body = request()
            run, approval_command = await approval(a, scope, await activate(a), body)
            before = await b.snapshot(scope, run.run_id)
            wrong = scope.model_copy(update={"assistant_id": uuid4()})
            for who, value, status in ((wrong, uuid4(), 404), (scope, body.input_id, 422)):
                with pytest.raises(Rejected) as error:
                    await revise(b, who, run.run_id, uuid4(), value)
                assert error.value.status == status
            async with a.transaction() as cur:
                await cur.execute(
                    "UPDATE runtime.rt_wait SET expires_at=clock_timestamp() WHERE wait_id=%s",
                    (approval_command.wait_id,),
                )
            with pytest.raises(Rejected) as expired:
                await revise(b, scope, run.run_id, uuid4(), uuid4())
            assert expired.value.status == 409
            assert await b.snapshot(scope, run.run_id) == before

    asyncio.run(check())


def test_revision_before_entry_keeps_first_start_deadline(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, limit = actor(), deadline()
            original = await a.direct(scope, request(start_before=limit))
            replacement = await revise(b, scope, original.run_id, uuid4(), uuid4())
            async with a.transaction() as cur:
                assert await one(
                    cur,
                    "SELECT start_before FROM runtime.rt_run WHERE run_id=%s",
                    (replacement.run_id,),
                ) == {"start_before": limit}

    asyncio.run(check())
