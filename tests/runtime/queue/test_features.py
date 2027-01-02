"""두 Runtime 연결과 등록한 Memory 대역. 실제 모델·전화·원본은 사용하지 않는다."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from app.runtime.queue.commands import Done, Next, Registry, Rejected, Request, Unconfirmed
from app.runtime.queue.feature_memory import MemoryService
from app.runtime.queue.features import Choice, Lookup, ReadResult, prepare, submit
from app.runtime.queue.model_wait import reconcile, resume
from app.runtime.queue.store import one

from .helpers import database, handlers
from .test_jobs import activate, actor, request
from .test_model_wait import Memory, due, pause, registered, start
from .test_pool import running, until
from .test_recovery import expire
from .test_store import cancel, interrupt_write

pytestmark = pytest.mark.runtime_db


class Source:
    def __init__(self):
        self.pause = pause()
        self.items = self.pause.candidates
        self.scope = actor()
        self.calls = []
        self.allowed = True
        self.result = Choice(
            attempt_id=uuid4(),
            state_version=2,
            result_id=uuid4(),
            result_version=4,
            output_guard_id=uuid4(),
            required=(1,),
            supporting=(3,),
        )
        self.read = ReadResult(
            result_id=uuid4(), result_version=1, output_guard_id=uuid4(), selection_required=True
        )
        self.service = MemoryService(
            service_id=uuid4(),
            generation=3,
            allowed=lambda cmd: self.allowed and cmd.scope == self.scope,
            may_stop=lambda cmd: cmd.scope == self.scope,
            execute=self.execute,
            candidates=lambda cmd: self.items,
            original=self.original,
        )

    def original(self, cmd, receipt):
        if (cmd, receipt) in self.calls:
            return self.result if cmd.call else self.read
        return None

    async def execute(self, cmd, receipt):
        self.calls.append((cmd, receipt))
        if cmd.call:
            raise TimeoutError
        return self.read

    def registry(self, service=None):
        return Registry(replace(handlers().lookup("demo@1"), memory_select=service or self.service))

    async def enter(self, queue):
        await queue.direct(self.scope, request())
        ticket = await queue.claim(await activate(queue), 0, uuid4())
        assert await queue.enter(ticket, uuid4())
        return ticket

    async def send(self, queue):
        ticket = await self.enter(queue)
        cmd = await submit(queue, ticket, uuid4(), self.pause)
        return cmd, self.calls[0][1]


def test_worker_read_has_no_model_and_selection_resumes_only_the_next_think(reopen):
    async def check():
        src = Source()
        checkpoint = uuid4()
        lookup = Lookup(
            branch_id=uuid4(), input_version=1, input_guard_id=uuid4(), deadline=src.pause.deadline
        )

        async def read(work, access):
            assert access.model is access.start_tool is access.start_change is None
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await access.feature(uuid4(), src.pause)
            cmd = await access.feature(uuid4(), lookup)
            result = await src.service.direct(a, work.scope, cmd)
            assert result == src.read and result.selection_required
            assert not await src.service.direct(b, work.scope, cmd)
            return Done(result_id=result.result_id, event_id=uuid4(), cursor_id=uuid4())

        async def think(work, access):
            assert access.model is None
            if work.model_result_id:
                assert work.model_result_id == src.result.result_id
                return Done(result_id=work.model_result_id)
            if work.checkpoint_id is None:
                return Next(checkpoint_id=checkpoint)
            assert work.checkpoint_id == checkpoint
            await access.feature(uuid4(), src.pause)
            return src.pause

        registry = Registry(
            replace(handlers(read).lookup("collect@1"), feature_read=src.service),
            replace(handlers(think).lookup("demo@1"), memory_select=src.service),
        )
        async with database(reopen, registry) as (a, b), running(a):
            first = await b.read(src.scope, Request(name="collect", input_id=uuid4()), uuid4())
            assert (await until(b, src.scope, first, "ended")).result_id == src.read.result_id
            assert len(src.calls) == 1 and not src.calls[0][0].call
            second = await b.direct(src.scope, request(first.task_id))
            assert (await until(b, src.scope, second, "waiting")).reason == "model"
            cmd, receipt = src.calls[-1]
            event = await src.service.finish(b, src.scope, cmd, receipt, src.result)
            assert await src.service.deliver(b, src.scope, cmd, receipt, event)
            assert (await until(b, src.scope, second, "ended")).result_id == src.result.result_id
            assert [cmd.call for cmd, _ in src.calls] == [None, src.pause.model_call_id]

    asyncio.run(check())


@pytest.mark.parametrize("early", [True, False])
def test_lost_reply_then_early_or_late_notice_and_sweep_adopt_once(reopen, early):
    async def check():
        src = Source()
        svc, scope = src.service, src.scope
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            ticket = cmd.ticket
            assert await submit(b, ticket, cmd.key.command_id, src.pause) == cmd
            assert (await svc.status(b, scope, cmd.key.command_id)).started

            async def notify():
                event = await svc.finish(a, scope, cmd, receipt, src.result)
                assert await svc.finish(b, scope, cmd, receipt, src.result) == event
                with pytest.raises(Rejected, match="FEATURE_MISMATCH"):
                    await svc.deliver(b, scope, cmd, uuid4(), event)
                sent = await asyncio.gather(
                    *(svc.deliver(q, scope, cmd, receipt, event) for q in (a, b))
                )
                assert sorted(sent) == [False, True]

            if early:
                await notify()
                assert (await a.snapshot(scope, ticket.run_id)).state == "busy"
            assert await a.settle(ticket, src.pause)
            assert await a.release(ticket)
            if not early:
                await notify()
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await svc.direct(b, scope, cmd)
            key = (scope, ticket.run_id, cmd.call)
            await asyncio.gather(reconcile(a, *key), b.sweep())
            job = await reconcile(b, *key)
            assert job and job == await reconcile(a, *key)
            assert (await svc.status(a, scope, cmd.key.command_id)).consumed
            new = await b.claim(await activate(b), 0, uuid4())
            assert new.job_id == job and await b.enter(new, uuid4())
            selected = await resume(b, new)
            assert selected.result_id == src.result.result_id
            assert selected.completion.admission.feature == cmd.key
            assert selected.required == (1,) and selected.supporting == (3,)
            assert await b.settle(new, Done(result_id=selected.result_id))
            assert await b.release(new)
            assert len(src.calls) == 1
            events = await a.events(scope, ticket.run_id)
            assert sum(e["event"] == "model_ready" for e in events) == 1

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_reservation_commit_loss_never_reissues_the_command(reopen, monkeypatch, committed):
    async def check():
        src = Source()
        svc, scope = src.service, src.scope
        async with database(reopen, src.registry()) as (a, b):
            ticket = await src.enter(a)
            key = uuid4()
            _, cmd, _ = await prepare(a, ticket, key, src.pause)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="FEATURE_UNCONFIRMED"):
                    await svc.accept(a, scope, cmd)
            assert await submit(b, ticket, key, src.pause) == cmd
            state = await svc.status(b, scope, key)
            assert bool(state.receipt_id) == committed
            assert not state.started and not src.calls
            assert await svc.cancel(b, scope, cmd)
            with pytest.raises(Rejected, match="FEATURE_CLOSED"):
                await svc.accept(a, scope, cmd)
            assert not await svc.stop_pending(a, scope, cmd)

    asyncio.run(check())


def test_immutable_command_owner_route_and_ticket_before_one_start(reopen):
    async def check():
        src = Source()
        svc, scope = src.service, src.scope
        async with database(reopen, src.registry()) as (a, b):
            ticket = await src.enter(a)
            key = uuid4()
            _, cmd, _ = await prepare(a, ticket, key, src.pause)
            for changed in (
                {"input_version": 7},
                {"decision_id": uuid4()},
                {"deadline": src.pause.deadline + timedelta(seconds=1)},
            ):
                with pytest.raises(Rejected, match="FEATURE_CONFLICT"):
                    await prepare(b, ticket, key, src.pause.model_copy(update=changed))
            with pytest.raises(Rejected, match="FEATURE_CONFLICT"):
                await prepare(b, ticket, uuid4(), src.pause)
            for name in ("user_id", "assistant_id", "account_id"):
                other = scope.model_copy(update={name: uuid4()})
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await svc.status(a, other, key)
                with pytest.raises(Rejected, match="FORBIDDEN"):
                    await svc.accept(a, other, cmd)
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await svc.cancel(a, other, cmd)
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await svc.deliver(a, other, cmd, uuid4(), uuid4())
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await replace(svc).status(a, scope, key)
            forged = cmd.model_copy(
                update={"key": cmd.key.model_copy(update={"reservation_id": uuid4()})}
            )
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await svc.accept(a, scope, forged)
            receipts = await asyncio.gather(*(svc.accept(q, scope, cmd) for q in (a, b)))
            assert receipts[0] == receipts[1]
            started = await asyncio.gather(*(svc.start(q, scope, cmd, receipts[0]) for q in (a, b)))
            assert sorted(started) == [False, True]
            await expire(a, ticket)
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await svc.start(b, scope, cmd, receipts[0])
            assert (await svc.status(b, scope, key)).started

    asyncio.run(check())


@pytest.mark.parametrize(
    "change", ["deleted", "renumbered", "corrected", "revoked", "route", "output"]
)
def test_restore_discards_the_entire_selection_when_one_reference_changes(reopen, change):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            await src.service.finish(a, src.scope, cmd, receipt, src.result)
            assert await a.settle(cmd.ticket, src.pause)
            assert await a.release(cmd.ticket)
            assert (await b.snapshot(src.scope, cmd.ticket.run_id)).state == "ready"
            if change == "revoked":
                src.allowed = False
            elif change == "route":
                b.registry = src.registry(replace(src.service, generation=4))
            elif change == "output":
                src.result = src.result.model_copy(update={"supporting": ()})
            elif change == "deleted":
                src.items = src.items[:1]
            else:
                changed = {"number": 2} if change == "renumbered" else {"version": 9}
                src.items = (src.items[0], src.items[1].model_copy(update=changed))
            new = await b.claim(await activate(b), 0, uuid4())
            assert not await b.enter(new, uuid4())
            assert (await b.snapshot(src.scope, new.run_id)).outcome == "forbidden"
            assert len(src.calls) == 1

    asyncio.run(check())


def test_cancel_after_handoff_keeps_only_the_original_stop_pending_until_proof(reopen):
    async def check():
        src = Source()
        svc, scope = src.service, src.scope
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            assert await a.settle(cmd.ticket, src.pause)
            assert await a.release(cmd.ticket)
            await b.decide(scope, cmd.ticket.run_id, cancel())
            with pytest.raises(Rejected, match="FEATURE_CLOSED"):
                await svc.finish(a, scope, cmd, receipt, src.result)
            src.allowed = False
            assert await svc.stop_pending(b, scope, cmd) == receipt
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await svc.status(a, scope, cmd.key.command_id)
            before = datetime.now(UTC) + timedelta(minutes=1)
            assert await b.prune(before) == 0
            assert await svc.stopped(a, scope, cmd, receipt, uuid4())
            assert not await svc.stop_pending(b, scope, cmd)
            assert await b.prune(before) == 1
            assert len(src.calls) == 1

    asyncio.run(check())


def test_conflicting_or_late_events_cannot_create_a_follow_up(reopen):
    async def check():
        src = Source()
        svc, scope = src.service, src.scope
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            await svc.finish(b, scope, cmd, receipt, src.result)
            assert not await svc.finish(
                a, scope, cmd, receipt, src.result.model_copy(update={"result_id": uuid4()})
            )
            assert (await svc.status(b, scope, cmd.key.command_id)).conflicted
            assert (await a.snapshot(scope, cmd.ticket.run_id)).outcome == "unconfirmed"
            assert await a.release(cmd.ticket)
            other = pause()
            src.pause, src.items = other, other.candidates
            src.calls.clear()
            cmd, receipt = await src.send(b)
            assert await b.settle(cmd.ticket, src.pause)
            assert await b.release(cmd.ticket)
            async with a.transaction() as cur:
                await cur.execute("""UPDATE runtime.rt_model_wait SET deadline=clock_timestamp(),
                    wake_at=clock_timestamp() WHERE consumed IS NULL""")
            await a.sweep()
            with pytest.raises(Rejected, match="FEATURE_CLOSED"):
                await svc.finish(a, scope, cmd, receipt, src.result)
            assert (await b.snapshot(scope, cmd.ticket.run_id)).outcome == "expired"
            async with b.transaction() as cur:
                assert not await one(
                    cur, "SELECT 1 FROM runtime.rt_model_wait WHERE next_job IS NOT NULL"
                )
            assert len(src.calls) == 1

    asyncio.run(check())


def test_notification_loss_is_repaired_by_original_result_lookup(reopen, monkeypatch):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            assert await a.settle(cmd.ticket, src.pause)
            assert await a.release(cmd.ticket)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=True)
                with pytest.raises(Rejected, match="FEATURE_UNCONFIRMED"):
                    await src.service.finish(a, src.scope, cmd, receipt, src.result)
            await b.setup()
            await due(b)
            await b.sweep()
            job = await reconcile(a, src.scope, cmd.ticket.run_id, cmd.call)
            assert job and len(src.calls) == 1

    asyncio.run(check())


@pytest.mark.parametrize("step", ["prepare", "start"])
def test_missing_commit_response_does_not_grant_another_send(reopen, monkeypatch, step):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            ticket = await src.enter(a)
            key = uuid4()
            if step == "start":
                _, cmd, _ = await prepare(a, ticket, key, src.pause)
                receipt = await src.service.accept(a, src.scope, cmd)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=True)
                with pytest.raises(Rejected, match="FEATURE_UNCONFIRMED"):
                    if step == "prepare":
                        await prepare(a, ticket, key, src.pause)
                    else:
                        await src.service.start(a, src.scope, cmd, receipt)
            assert (await src.service.status(b, src.scope, key)).started == (step == "start")
            await submit(b, ticket, key, src.pause)
            assert not src.calls

    asyncio.run(check())


@pytest.mark.parametrize("during_commit", ["cancel", "expire", "revoke"])
def test_start_commit_delay_cannot_send_after_a_stop(reopen, monkeypatch, during_commit):
    async def check():
        src = Source()
        original = MemoryService.start
        async with database(reopen, src.registry()) as (a, b):
            ticket = await src.enter(a)

            async def delayed(service, queue, scope, cmd, receipt):
                assert await original(service, queue, scope, cmd, receipt)
                if during_commit == "cancel":
                    assert await service.cancel(b, scope, cmd)
                elif during_commit == "expire":
                    await expire(b, ticket)
                else:
                    src.allowed = False
                return True

            monkeypatch.setattr(MemoryService, "start", delayed)
            with pytest.raises(Rejected, match="FEATURE_CLOSED|STALE_TICKET|FORBIDDEN"):
                await submit(a, ticket, uuid4(), src.pause)
            assert not src.calls

    asyncio.run(check())


@pytest.mark.parametrize("change", ["none", "revoke", "delete"])
def test_direct_winner_blocks_handoff_and_rechecks_until_settle(reopen, change):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            await src.service.finish(a, src.scope, cmd, receipt, src.result)
            assert await src.service.direct(b, src.scope, cmd) == src.result
            assert not await a.settle(cmd.ticket, src.pause)
            if change == "revoke":
                src.allowed = False
            if change == "delete":
                src.items = src.items[:1]
            if change != "none":
                with pytest.raises(Rejected, match="FORBIDDEN"):
                    await b.check(cmd.ticket)
            assert await b.settle(cmd.ticket, Done(result_id=src.result.result_id))
            snapshot = await a.snapshot(src.scope, cmd.ticket.run_id)
            assert snapshot.outcome == ("succeeded" if change == "none" else "failed")
            assert bool(snapshot.result_id) == (change == "none")
            assert len(src.calls) == 1
            assert not await reconcile(a, src.scope, cmd.ticket.run_id, cmd.call)

    asyncio.run(check())


def test_changing_to_local_adapter_does_not_admit_the_same_decision(reopen):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            cmd, _ = await src.send(a)
            local = Memory()
            b.registry = registered(local)
            assert await b.settle(cmd.ticket, src.pause)
            assert local.admits == 0 and len(src.calls) == 1
            assert (await a.snapshot(src.scope, cmd.ticket.run_id)).outcome == "failed"

    asyncio.run(check())


def test_changing_to_feature_service_cannot_send_a_previous_local_decision(reopen):
    async def check():
        local = Memory()
        local.ready = True
        src = Source()
        async with database(reopen, registered(local)) as (a, b):
            src.scope, first, prior = await start(a, local)
            assert await a.settle(first, prior)
            assert await a.release(first)
            second = await a.claim(first.instance_id, 0, uuid4())
            assert await a.enter(second, uuid4())
            assert await a.settle(second, Next(checkpoint_id=uuid4()))
            assert await a.release(second)
            b.registry = src.registry()
            third = await b.claim(first.instance_id, 0, uuid4())
            assert await b.enter(third, uuid4())
            for key in ("decision_id", "interrupt_id", "model_call_id"):
                replay = src.pause.model_copy(update={key: getattr(prior, key)})
                with pytest.raises(Rejected, match="FEATURE_CONFLICT"):
                    await submit(b, third, uuid4(), replay)
            assert local.admits == 1 and not src.calls

    asyncio.run(check())


@pytest.mark.parametrize("damage", ["receipt", "command", "consumption"])
def test_resume_requires_the_original_feature_and_its_receipt(reopen, damage):
    async def check():
        src = Source()
        async with database(reopen, src.registry()) as (a, b):
            cmd, receipt = await src.send(a)
            await src.service.finish(a, src.scope, cmd, receipt, src.result)
            assert await a.settle(cmd.ticket, src.pause)
            assert await a.release(cmd.ticket)
            async with b.transaction() as cur:
                if damage == "receipt":
                    await cur.execute("DELETE FROM runtime.rt_feature_reply")
                elif damage == "command":
                    await cur.execute("UPDATE runtime.rt_feature SET envelope='{}'::jsonb")
                else:
                    await cur.execute("UPDATE runtime.rt_feature SET consumed=false")
            new = await b.claim(await activate(b), 0, uuid4())
            assert not await b.enter(new, uuid4())
            assert (await a.snapshot(src.scope, new.run_id)).outcome == "forbidden"
            assert len(src.calls) == 1

    asyncio.run(check())


@pytest.mark.parametrize("lost", [False, True])
def test_worker_wrongly_returning_pause_after_direct_cannot_stop_the_pool(
    reopen, monkeypatch, lost
):
    async def check():
        src = Source()

        async def execute(work, access):
            cmd = await access.feature(uuid4(), src.pause)
            _, receipt = src.calls[0]
            await src.service.finish(a, src.scope, cmd, receipt, src.result)
            assert await src.service.direct(a, src.scope, cmd) == src.result
            return src.pause

        registry = Registry(
            replace(handlers(execute).lookup("demo@1"), memory_select=src.service),
            replace(handlers().lookup("demo@1"), name="other"),
        )
        async with database(reopen, registry) as (a, b), running(a):
            original = a.settle
            lost_response = False

            async def settle(ticket, outcome):
                nonlocal lost_response
                committed = await original(ticket, outcome)
                if lost and isinstance(outcome, Unconfirmed) and committed and not lost_response:
                    lost_response = True
                    raise psycopg.OperationalError("after commit")
                return committed

            monkeypatch.setattr(a, "settle", settle)
            first = await b.direct(src.scope, request())
            assert (await until(b, src.scope, first, "ended")).outcome == "unconfirmed"
            other = await b.direct(src.scope, Request(name="other", input_id=uuid4()))
            assert (await until(b, src.scope, other, "ended")).outcome == "succeeded"
            assert lost_response == lost
            assert len(src.calls) == 1

    asyncio.run(check())
