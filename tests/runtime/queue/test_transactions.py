"""접수·선점·정리·결정의 커밋 순서와 원자성."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from app.contracts import Scope
from app.runtime.queue.commands import Decision, Failed, Registry, Rejected, Tool
from app.runtime.queue.store import one

from .helpers import database
from .test_jobs import activate, actor, finish, request, schedule
from .test_resources import prepare
from .test_store import cancel, park

pytestmark = pytest.mark.runtime_db


async def overlap(monkeypatch, first, second, write, contend):
    """첫 변경이 끝난 뒤 커밋하기 전에 다른 API도 같은 행을 쓰도록 한다."""
    written, started = asyncio.Event(), asyncio.Event()
    left, right = first.transaction, second.transaction

    @asynccontextmanager
    async def hold_commit():
        async with left() as cur:
            yield cur
            written.set()
            await started.wait()

    @asynccontextmanager
    async def enter_during_write():
        await written.wait()
        async with right() as cur:
            started.set()
            yield cur

    with monkeypatch.context() as patch:
        patch.setattr(first, "transaction", hold_commit)
        patch.setattr(second, "transaction", enter_during_write)
        async with asyncio.timeout(5):
            return await asyncio.gather(write, contend, return_exceptions=True)


@pytest.mark.parametrize("version", [1, 2])
def test_first_submission_pins_the_version_before_account_selection(reopen, monkeypatch, version):
    async def check():
        async with database(reopen) as (a, b):
            b.registry = Registry(replace(a.registry.lookup("demo@1"), version=2))
            scope = Scope(user_id=uuid4(), assistant_id=uuid4())
            first, second = (a, b) if version == 1 else (b, a)
            for conflict in (False, True):
                key, payload = uuid4(), request()
                other = request() if conflict else payload
                saved, replay = await overlap(
                    monkeypatch,
                    first,
                    second,
                    first.direct(scope, payload, key),
                    second.direct(scope, other, key),
                )
                assert saved.handler == f"demo@{version}"
                if conflict:
                    assert isinstance(replay, Rejected) and replay.code == "KEY_CONFLICT"
                else:
                    assert replay == saved
                assert await second.request_status(scope, key) == saved
                assert await second.events(scope, saved.run_id) == [{"seq": 1, "event": "accepted"}]

    asyncio.run(check())


def test_claim_rollback_restores_run_fairness_slot_and_reservation(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            node, key = await activate(a), uuid4()
            run = await prepare(a, node, actor(), Tool.BROWSER)
            await schedule(b, actor())  # 사용자와 배경 후보가 모두 있어야 차례가 바뀐다.

            async def inspect(cur):
                return await one(
                    cur,
                    """
                    SELECT r.state,r.revision,r.job_id,r.generation,r.ready_at,p.turn,p.dispatch,
                           u.last_dispatch,
                           (SELECT count(*) FROM runtime.rt_ticket WHERE NOT released) AS busy,
                           (SELECT count(*) FROM runtime.rt_resource WHERE claim_id=%s) AS slots,
                           (SELECT count(*) FROM runtime.rt_event WHERE run_id=r.run_id) AS events
                    FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
                    JOIN runtime.rt_turn u ON u.user_id=t.user_id AND u.lane=r.lane
                    CROSS JOIN runtime.rt_policy p WHERE r.run_id=%s AND p.name='claim'
                    """,
                    (key, run),
                )

            async with b.transaction() as cur:
                before = await inspect(cur)
            transaction = a.transaction

            @asynccontextmanager
            async def fail_after_assignment():
                async with transaction() as cur:
                    yield cur
                    changed = await inspect(cur)
                    assert changed["state"] == "busy"
                    assert changed["busy"] == changed["slots"] == 1
                    for name in ("generation", "turn", "dispatch", "revision", "events"):
                        assert changed[name] == before[name] + 1
                    raise psycopg.OperationalError("before commit")

            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", fail_after_assignment)
                with pytest.raises(psycopg.OperationalError, match="before commit"):
                    await a.claim(node, 0, key)
            async with b.transaction() as cur:
                assert await inspect(cur) == before
                assert not await one(
                    cur, "SELECT 1 FROM runtime.rt_ticket WHERE claim_id=%s", (key,)
                )
            retry = await b.claim(node, 0, key)
            assert (retry.run_id, retry.job_id, retry.generation) == (
                run,
                before["job_id"],
                before["generation"] + 1,
            )
            async with a.transaction() as cur:
                saved = await inspect(cur)
                assert saved["dispatch"] == before["dispatch"] + 1
                assert saved["busy"] == saved["slots"] == 1

    asyncio.run(check())


def test_sweep_stops_at_100_and_drains_mixed_causes_on_the_next_pass(reopen):
    async def check():
        async with database(reopen) as (a, b):
            node, scope = await activate(a), actor()
            parent = await a.direct(scope, request())
            child = await a.direct(scope, request(parent.task_id))
            await finish(a, await a.claim(node, 0, uuid4()), Failed())
            for _ in range(99):
                pending = await a.direct(actor(), request())
                await park(a, pending.run_id, expired=True)
            late = await b.direct(
                scope, request(start_before=datetime.now(UTC) - timedelta(days=1))
            )
            live = await b.direct(scope, request())
            assert await a.sweep() == 100
            assert await b.sweep() == 1
            assert await a.sweep() == 0
            for run, reason in [(parent, "failed"), (child, "blocked"), (late, "expired")]:
                assert (await b.snapshot(scope, run.run_id)).outcome == reason
            assert (await b.snapshot(scope, live.run_id)).state == "ready"
            async with b.transaction() as cur:
                counts = await one(
                    cur,
                    """
                    SELECT count(*) AS total FROM runtime.rt_wait w
                    JOIN runtime.rt_run r USING(run_id) JOIN runtime.rt_event e USING(run_id)
                    WHERE w.consumed='expired' AND r.outcome='expired'
                      AND e.event='expired' AND e.seq=r.revision
                """,
                )
                assert counts["total"] == 99

    asyncio.run(check())


@pytest.mark.parametrize("answer_first", [True, False], ids=["answer-first", "cancel-first"])
def test_answer_and_cancel_preserve_only_committed_input(reopen, monkeypatch, answer_first):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = (await a.direct(scope, request())).run_id
            wait, choice, _ = await park(a, run)
            answer = Decision(command_id=uuid4(), action="answer", wait_id=wait, value_id=choice)
            stop = cancel()
            first, second = (answer, stop) if answer_first else (stop, answer)
            results = await overlap(
                monkeypatch, a, b, a.decide(scope, run, first), b.decide(scope, run, second)
            )
            answer_result, cancelled = results if answer_first else reversed(results)
            assert cancelled.seq == (4 if answer_first else 3)
            assert await b.status(scope, stop.command_id) == cancelled
            final = await b.snapshot(scope, run)
            assert (final.outcome, final.wait_id, final.revision) == (
                "cancelled",
                None,
                cancelled.seq,
            )
            receipt = await a.status(scope, answer.command_id)
            if answer_first:
                assert receipt == answer_result and receipt.seq == 3
                assert await b.decide(scope, run, answer) == receipt
                expected = ["answer", "cancelled"]
            else:
                assert receipt is None
                assert isinstance(answer_result, Rejected) and answer_result.code == "ENDED"
                expected = ["cancelled"]
            assert [row["event"] for row in await a.events(scope, run, after=2)] == expected
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    """
                    SELECT w.consumed,w.next_job,r.job_id,c.decision FROM runtime.rt_wait w
                    JOIN runtime.rt_run r USING(run_id)
                    LEFT JOIN runtime.rt_client_command c ON c.run_id=r.run_id AND c.command_id=%s
                    WHERE w.wait_id=%s
                """,
                    (answer.command_id, wait),
                )
                assert row["job_id"] is None
                assert row["consumed"] == expected[0]
                assert (row["next_job"] is not None) == answer_first
                assert row["decision"] == (answer.model_dump(mode="json") if answer_first else None)

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_disconnected_answer_with_unavailable_lookup_recovers_from_original_record(
    reopen, monkeypatch, committed
):
    async def check():
        async with database(reopen) as (a, b), asyncio.timeout(10):
            scope = actor()
            run = (await a.direct(scope, request())).run_id
            wait, choice, _ = await park(a, run)
            command = Decision(command_id=uuid4(), action="answer", wait_id=wait, value_id=choice)
            at_boundary = asyncio.Event()
            transaction = a.transaction

            @asynccontextmanager
            async def pause():
                async with transaction() as cur:
                    yield cur
                    if not committed:
                        at_boundary.set()
                        await asyncio.Future()
                at_boundary.set()
                await asyncio.Future()

            @asynccontextmanager
            async def unavailable():
                async with transaction() as cur:
                    await cur.connection.close()
                    yield cur

            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", pause)
                pending = asyncio.create_task(a.decide(scope, run, command))
                await at_boundary.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                patch.setattr(a, "transaction", unavailable)
                with pytest.raises(Rejected, match="LOOKUP_UNAVAILABLE") as exc:
                    await a.status(scope, command.command_id)
                assert exc.value.status == 503

            receipt = await b.status(scope, command.command_id)
            assert (receipt is not None) == committed
            assert (await b.snapshot(scope, run)).state == ("ready" if committed else "waiting")
            saved = await b.decide(scope, run, command)
            assert saved.seq == 3
            assert await b.events(scope, run, after=2) == [{"seq": 3, "event": "answer"}]

    asyncio.run(check())


@pytest.mark.parametrize("commit", [False, True])
def test_reconcile_waits_for_claim_transaction_to_finish(reopen, monkeypatch, commit):
    async def check():
        async with database(reopen) as (a, b), asyncio.timeout(10):
            await a.direct(actor(), request())
            node = await activate(a)
            key = uuid4()
            transaction = a.transaction
            written, finish = asyncio.Event(), asyncio.Event()

            @asynccontextmanager
            async def pause():
                async with transaction() as cur:
                    yield cur
                    written.set()
                    await finish.wait()
                    if not commit:
                        raise psycopg.OperationalError("rollback")

            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", pause)
                original = asyncio.create_task(a.claim(node, 0, key))
                await written.wait()
                lookup = asyncio.create_task(b.claim(node, 0, key, reconcile=True))
                done, _ = await asyncio.wait({lookup}, timeout=0.05)
                finish.set()
                saved, observed = await asyncio.gather(original, lookup, return_exceptions=True)
            assert not done
            if commit:
                assert saved == observed and observed.claim_id == key
            else:
                assert isinstance(saved, psycopg.OperationalError) and observed is None
                assert await b.claim(node, 0, uuid4())

    asyncio.run(check())
