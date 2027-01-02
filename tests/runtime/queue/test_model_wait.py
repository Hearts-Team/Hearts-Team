"""공통 PostgreSQL 거래에 참여하는 시험용 원장. 실제 Gateway·모델은 호출하지 않는다."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.runtime.queue.commands import Done, Registry, Rejected
from app.runtime.queue.model_wait import (
    Adapter,
    Admission,
    Candidate,
    Completion,
    ModelPause,
    Selection,
    reconcile,
    resume,
)
from app.runtime.queue.store import one

from .helpers import CLEAR_TIMEOUT, database, handlers
from .test_jobs import activate, actor, request
from .test_recovery import recover_one
from .test_store import cancel, interrupt_write

pytestmark = pytest.mark.runtime_db


def pause():
    now = datetime.now(UTC)
    return ModelPause(
        checkpoint_id=uuid4(),
        checkpoint_version=2,
        graph_version=3,
        interrupt_id=uuid4(),
        plan_id=uuid4(),
        plan_version=4,
        decision_id=uuid4(),
        model_call_id=uuid4(),
        input_version=2,
        input_guard_id=uuid4(),
        candidates=tuple(Candidate(number=n, item_id=uuid4(), version=n + 1) for n in (1, 3)),
        deadline=now + timedelta(minutes=1),
        use_until=now + timedelta(minutes=3),
        interval_seconds=5,
        rechecks=8,
    )


class Memory(Adapter):
    def __init__(self):
        self.admits = self.inspections = 0
        self.ready = False
        self.core = self.memory = None

    async def admit(self, cur, origin):
        self.admits += 1
        admission = Admission(origin=origin, receipt_id=uuid4())
        await cur.execute(
            "INSERT INTO runtime.test_model_admission VALUES (%s,%s)",
            (origin.pause.model_call_id, Jsonb(admission.model_dump(mode="json"))),
        )
        self.core = Completion(
            admission=admission,
            status="finished",
            availability="ready",
            state_version=3,
            attempt_id=uuid4(),
            result_version=1,
        )
        self.memory = Selection(completion=self.core, output_guard_id=uuid4(), result_id=uuid4())
        return admission

    async def inspect(self, cur, admission):
        self.inspections += 1
        row = await one(
            cur,
            "SELECT body FROM runtime.test_model_admission WHERE call_id=%s",
            (admission.origin.pause.model_call_id,),
        )
        assert admission == Admission.model_validate(row["body"])
        return self.core if self.ready else None

    async def receive(self, cur, admission):
        return self.memory


async def start(queue, adapter):
    scope, outcome = actor(), pause()
    if adapter:
        async with queue.transaction() as cur:
            await cur.execute(f"SET LOCAL statement_timeout = '{CLEAR_TIMEOUT}'")
            await cur.execute("""CREATE TABLE IF NOT EXISTS runtime.test_model_admission (
                 call_id uuid PRIMARY KEY, body jsonb NOT NULL)""")
            await cur.execute("DELETE FROM runtime.test_model_admission")
    await queue.direct(scope, request())
    ticket = await queue.claim(await activate(queue), 0, uuid4())
    assert await queue.enter(ticket, uuid4())
    return scope, ticket, outcome


def registered(adapter):
    return Registry(replace(handlers().lookup("demo@1"), memory_select=adapter))


@pytest.mark.parametrize("committed", [False, True])
def test_early_result_and_admission_share_commit_even_if_worker_exits(
    reopen, monkeypatch, committed
):
    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            scope, old, outcome = await start(a, adapter)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(psycopg.OperationalError):
                    await a.settle(old, outcome)
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    """SELECT
                    (SELECT count(*) FROM runtime.test_model_admission) AS admissions,
                    (SELECT count(*) FROM runtime.rt_model_wait WHERE consumed='ready') AS adopted""",
                )
                assert row == {"admissions": int(committed), "adopted": int(committed)}
            assert (await a.settle(old, outcome)) is not committed
            assert not await b.settle(old, outcome)
            assert adapter.admits == (1 if committed else 2)
            job = await reconcile(b, scope, old.run_id, outcome.model_call_id)
            other = await activate(b)
            assert job and not await b.claim(other, 0, uuid4())
            await recover_one(b, old)
            ticket = await b.claim(other, 0, uuid4())
            assert ticket.job_id == job != old.job_id
            assert ticket.generation > old.generation
            assert await b.revoke(ticket)
            new = await b.claim(other, 0, uuid4())
            assert new.job_id == job and new.generation == ticket.generation + 1
            _, work = await b.enter(new, uuid4())
            assert work.checkpoint_id == outcome.checkpoint_id
            assert work.model_result_id == adapter.memory.result_id
            assert await resume(b, new) == adapter.memory
            assert adapter.memory.completion.admission.origin.ticket == old
            assert adapter.memory.completion.admission.origin.pause == outcome
            for stale in (old, ticket):
                with pytest.raises(Rejected, match="STALE_TICKET"):
                    await resume(b, stale)
            assert adapter.admits == (1 if committed else 2)
            assert await b.settle(new, Done(result_id=uuid4()))
            assert await b.release(new)

    asyncio.run(check())


def test_reentering_the_same_decision_with_new_call_id_cannot_readmit(reopen):
    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            scope, old, outcome = await start(a, adapter)
            assert await a.settle(old, outcome)
            assert await a.release(old)
            new = await b.claim(await activate(b), 0, uuid4())
            assert await b.enter(new, uuid4())
            assert await b.settle(new, outcome.model_copy(update={"model_call_id": uuid4()}))
            assert await b.release(new)
            assert (await a.snapshot(scope, old.run_id)).outcome == "failed"
            assert adapter.admits == 1

    asyncio.run(check())


async def due(queue):
    async with queue.transaction() as cur:
        await cur.execute("UPDATE runtime.rt_model_wait SET wake_at=clock_timestamp()")


def test_repeated_notices_preserve_the_last_scheduled_inspection(reopen):
    async def check():
        adapter = Memory()
        async with database(reopen, registered(adapter)) as (a, b):
            scope, old, outcome = await start(a, adapter)
            pause = outcome.model_copy(update={"rechecks": 1, "interval_seconds": 120})
            assert await a.settle(old, pause)
            assert await a.release(old)
            key = (scope, old.run_id, outcome.model_call_id)
            assert not any(await asyncio.gather(reconcile(a, *key), reconcile(b, *key)))
            assert adapter.inspections == 1
            async with a.transaction() as cur:
                assert await one(
                    cur,
                    "SELECT 1 FROM runtime.rt_model_wait WHERE remaining=1 AND wake_at<deadline",
                )
            adapter.ready = True
            await due(b)
            await asyncio.gather(reconcile(a, *key), b.sweep())
            assert await reconcile(a, *key)
            assert adapter.inspections == 2 and adapter.admits == 1
            assert (await b.snapshot(scope, old.run_id)).state == "ready"

    asyncio.run(check())


def test_wrong_origin_or_missing_l4_cannot_resume_and_duplicate_receives_share_job(
    reopen, monkeypatch
):
    async def check():
        adapter = Memory()
        async with database(reopen, registered(adapter)) as (a, b):
            scope, old, outcome = await start(a, adapter)
            assert await a.settle(old, outcome)
            assert await a.release(old)
            key = (scope, old.run_id, outcome.model_call_id)
            with pytest.raises(Rejected, match="NOT_FOUND"):
                await reconcile(a, actor(), *key[1:])
            assert not await reconcile(a, scope, old.run_id, uuid4())
            adapter.ready = True
            core, memory = adapter.core, adapter.memory
            origin = core.admission.origin
            stale = origin.model_copy(update={"ticket": old.model_copy(update={"generation": 0})})
            adapter.core = core.model_copy(
                update={"admission": core.admission.model_copy(update={"origin": stale})}
            )
            await due(a)
            assert not await reconcile(a, *key)
            adapter.core, adapter.memory = core, None
            await due(a)
            assert not await reconcile(a, *key)
            adapter.memory = memory.model_copy(
                update={"completion": core.model_copy(update={"attempt_id": uuid4()})}
            )
            await due(b)
            assert not await reconcile(b, *key)
            assert adapter.inspections == 4
            waiting = await b.snapshot(scope, old.run_id)
            assert waiting.state == "waiting" and waiting.reason == "model"
            adapter.memory = memory
            await due(a)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=False)
                with pytest.raises(Rejected, match="MODEL_UNCONFIRMED"):
                    await reconcile(a, *key)
            assert await b.snapshot(scope, old.run_id) == waiting
            left, right = await asyncio.gather(reconcile(a, *key), reconcile(b, *key))
            assert left and left == right
            assert adapter.admits == 1
            assert [e["event"] for e in await a.events(scope, old.run_id)].count("model_ready") == 1

    asyncio.run(check())


@pytest.mark.parametrize("case", ["cancel", "expire", "forbidden", "unavailable", "lost_notice"])
def test_only_verified_live_wait_survives_missing_notification(reopen, case):
    async def check():
        adapter = Memory()
        async with database(reopen, registered(adapter)) as (a, b):
            scope, old, outcome = await start(a, adapter)
            assert await a.settle(old, outcome)
            assert await a.release(old)
            adapter.ready = True
            if case == "cancel":
                await b.decide(scope, old.run_id, cancel())
            if case == "forbidden":
                spec = b.registry.lookup("demo@1")
                b.registry = Registry(
                    replace(spec, authorize=lambda *args: args[-2] != "model_result")
                )
            if case == "unavailable":
                adapter.core = adapter.core.model_copy(update={"availability": "unavailable"})
            async with b.transaction() as cur:
                if case == "expire":
                    await cur.execute("UPDATE runtime.rt_model_wait SET deadline=clock_timestamp()")
                await cur.execute("UPDATE runtime.rt_model_wait SET wake_at=clock_timestamp()")
            await b.sweep()
            state = await b.snapshot(scope, old.run_id)
            if case == "lost_notice":
                assert state.state == "ready" and adapter.inspections == 2
                spec = b.registry.lookup("demo@1")
                b.registry = Registry(
                    replace(spec, authorize=lambda *args: args[-2] != "model_result")
                )
                new = await b.claim(await activate(b), 0, uuid4())
                assert not await b.enter(new, uuid4())
                assert (await b.snapshot(scope, old.run_id)).outcome == "forbidden"
            else:
                assert (
                    state.outcome
                    == {
                        "cancel": "cancelled",
                        "expire": "expired",
                        "forbidden": "forbidden",
                        "unavailable": "failed",
                    }[case]
                )
                assert not await reconcile(a, scope, old.run_id, outcome.model_call_id)
                assert not await b.claim(await activate(b), 0, uuid4())
            assert adapter.admits == 1

    asyncio.run(check())


def test_unregistered_handler_never_hands_off_or_falls_back_to_model(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, old, outcome = await start(a, None)
            assert await a.settle(old, outcome)
            assert (await b.snapshot(scope, old.run_id)).outcome == "failed"
            assert not await reconcile(b, scope, old.run_id, outcome.model_call_id)

    asyncio.run(check())
