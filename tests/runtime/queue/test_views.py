"""실제 저장 거래의 롤백, 여러 화면의 독립된 위치와 재접속 경계."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4

import psycopg
import pytest

from app.runtime import runs
from app.runtime.clarification import QuestionInput
from app.runtime.events import RunEvent
from app.runtime.queue import views
from app.runtime.queue.commands import Decision, Done, Next, Recorded, Registry, Rejected
from app.runtime.queue.receipts import Intake
from app.runtime.queue.store import emit, one
from app.runtime.queue.views import Cursor, Grant, Replay, Views

from ..run_helpers import Bank, call, question, script, start, use
from ..test_event_restore import pending_record
from .helpers import database
from .test_external import call as phone_call
from .test_external import event, receive
from .test_jobs import activate, finish
from .test_recovery import recover_one
from .test_store import actor, cancel, interrupt_write, park, request
from .test_transactions import overlap

pytestmark = pytest.mark.runtime_db


def grant(*, interactive=True):
    return Grant(
        recipient=uuid4(),
        policy=uuid4(),
        interactive=interactive,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )


def position(sync, seq=None):
    return Cursor(
        run_id=sync.run_id, view_id=sync.view_id, seq=sync.through if seq is None else seq
    )


def supported():
    return Replay(lambda sync: len(sync.model_dump_json().encode()), 16384, monotonic() + 10)


def test_publication_and_wait_commit_once_even_if_reply_is_missing(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            scope, rights, reader = actor(), grant(), grant(interactive=False)
            api, observer = Views(b, lambda *_: rights), Views(b, lambda *_: reader)
            intake = Intake(a, lambda *_: True)
            run = await a.direct(scope, request())
            rid = run.run_id
            original = await api.recover(scope, rid)
            limited = await observer.recover(scope, rid)
            wait, choice, _ = await park(a, rid, "approval")
            pending = await api.recover(scope, rid, position(original), replay=supported())
            assert (pending.through, pending.wait_id, pending.status) == (
                1,
                wait,
                "waiting_approval",
            )
            private = await observer.recover(scope, rid, position(limited), replay=supported())
            assert private.through == 0 and private.wait_id is None and private.status == "running"
            key = await intake.issue(scope, uuid4(), run_id=rid, expires_at=rights.expires_at)
            command = Decision(command_id=key, action="approve", wait_id=wait, value_id=choice)
            publish = views.publish

            async def fail(*args):
                await publish(*args)
                raise psycopg.OperationalError("after view write")

            with monkeypatch.context() as patch:
                patch.setattr(views, "publish", fail)
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await intake.decide(scope, rid, command)
            assert (await intake.command_status(scope, key)).state == "unknown_outcome"
            assert (await b.snapshot(scope, rid)).wait_id == wait
            assert (
                await api.recover(scope, rid, position(original), replay=supported())
            ) == pending
            assert len(await a.events(scope, rid)) == 2
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=True)
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await intake.decide(scope, rid, command)
            accepted = await intake.command_status(scope, key)
            assert accepted.state == "accepted"
            assert await intake.decide(scope, rid, command) == accepted
            replayed = await api.recover(scope, rid, position(pending), replay=supported())
            assert replayed.wait_id is None and [p.seq for p in replayed.events] == [2]
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    """SELECT started_by,next_job,job_id,kind FROM runtime.rt_wait
                    JOIN runtime.rt_run USING(run_id) WHERE wait_id=%s""",
                    (wait,),
                )
                assert row["next_job"] == row["job_id"] and row["kind"] == "change"
                assert not row["started_by"]
            await b.decide(scope, rid, cancel())
            for screen, previous, expected in ((api, replayed, 3), (observer, private, 1)):
                last = await screen.recover(scope, rid, position(previous), replay=supported())
                assert last.through == expected and last.events[-1].status == "cancelled"
                assert last.events[-1].kind == "result"
            assert (await b.snapshot(scope, rid)).revision == 4

    asyncio.run(check())


@pytest.mark.parametrize(
    "case",
    ["empty", "64", "65", "gap", "expired", "smaller", "unsupported", "timeout", "policy", "reset"],
)
def test_replay_only_when_entire_missing_range_is_safe(reopen, case):
    async def check():
        async with database(reopen) as (a, b):
            scope, rights = actor(), grant()
            api = Views(b, lambda *_: rights)
            rid = (await a.direct(scope, request())).run_id
            initial = await api.recover(scope, rid)
            options = supported()
            n = {"empty": 0, "64": 64, "65": 65}.get(case, 3)
            async with a.transaction() as cur:
                for _ in range(n):
                    await emit(cur, rid, "continued", source=uuid4())
                assert (await one(cur, "SELECT count(*) AS n FROM runtime.rt_view_event"))[
                    "n"
                ] == min(n, 64)
                if case == "gap":
                    await cur.execute("DELETE FROM runtime.rt_view_event WHERE seq=2")
                if case == "expired":
                    await cur.execute("UPDATE runtime.rt_view SET expires_at=clock_timestamp()")
            if case == "smaller":
                options = replace(options, max_bytes=1)
            if case == "unsupported":
                options = replace(options, encoded_size=lambda _: None)
            if case == "timeout":
                options = replace(options, deadline=monotonic())
            if case == "policy":
                rights = rights.model_copy(update={"policy": uuid4(), "interactive": False})
            cursor = None if case == "reset" else position(initial)
            result = await api.recover(scope, rid, cursor, replay=options)
            if case in ("empty", "64"):
                assert result.mode == "replay" and result.view_id == initial.view_id
                assert [p.seq for p in result.events] == list(range(1, n + 1))
                assert result.through == n
            else:
                assert result.mode == "snapshot" and result.view_id != initial.view_id
                assert result.through == 0 and result.events == ()
            with pytest.raises(Rejected, match="INVALID_CURSOR"):
                await api.recover(scope, rid, position(result, n + 1), replay=supported())
            with pytest.raises(Rejected, match="NOT_FOUND"):
                await api.recover(actor(), rid)
            rights = None
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await api.recover(scope, rid, position(result), replay=supported())
            assert len(await b.events(scope, rid)) == n + 1

    asyncio.run(check())


def test_graph_and_queue_positions_survive_upgrade_without_renumbering(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, rights = actor(), grant()
            run = await a.direct(scope, request())
            rid = run.run_id
            api = Views(b, lambda *_: rights)
            await b.setup()
            before = await api.recover(scope, rid)
            node = await activate(a)
            data = {
                "run_id": str(rid),
                "task_id": str(run.task_id),
                "sequence": 9,
                "event_type": "tool_completed",
                "occurred_at": "2025-01-01T00:00:00Z",
                "call_index": 1,
                "tool_name": "look",
            }
            event = RunEvent.create(1, "agent", data, sse_id=6)
            first = await a.claim(node, 0, uuid4())
            await finish(a, first, Recorded(Next(checkpoint_id=uuid4()), (event,)))
            second = await a.claim(node, 0, uuid4())
            await finish(a, second, Recorded(Done(result_id=uuid4()), (event,)))
            await b.setup()
            result = await api.recover(scope, rid, position(before), replay=supported())
            assert result.through == 3 and result.status == "completed"
            assert [(v.seq, v.revision) for v in result.events] == [(1, 3), (2, 3), (3, 5)]
            assert [e["seq"] for e in await b.events(scope, rid)] == [1, 2, 3, 4, 5]
            assert "look" not in result.model_dump_json()
            async with a.transaction() as cur:
                await cur.execute("SELECT * FROM runtime.rt_event WHERE internal_seq IS NOT NULL")
                (origin,) = await cur.fetchall()
                assert (
                    origin["internal_seq"],
                    origin["sse_id"],
                    origin["agent_sequence"],
                    origin["seq"],
                ) == (1, 6, 9, None)
                assert "look" not in str(origin)
                assert (await one(cur, "SELECT count(*) AS n FROM runtime.rt_ticket"))["n"] == 2

    asyncio.run(check())


def test_saved_sse_is_snapshot_only_without_new_job(reopen, monkeypatch):
    model = script([call(amount=3)])
    use(monkeypatch, model, Bank().spec())

    async def check():
        async with database(reopen) as (a, b), reopen() as storage:
            rights = grant()
            api = Views(a, lambda *_: rights)
            run, row = await pending_record(storage)
            rid, scope = run.id, run.task.scope
            key = str(rid)
            row.pop("last_sse_id")
            row["events"] = list(run.events)
            await storage.store.aput(runs.RUNS, key, row)
            initial = await storage.store.aget(runs.RUNS, key, refresh_ttl=False)
            first = await api.recover(scope, rid)
            again = await api.recover(scope, rid, position(first, 99), replay=supported())
            assert again.mode == first.mode == "snapshot" and first.view_id != again.view_id
            assert again.status == "waiting_approval" and again.through == 0
            assert not again.events and again.wait_id is None
            assert (
                await storage.store.aget(runs.RUNS, key, refresh_ttl=False)
            ).updated_at == initial.updated_at
            with pytest.raises(Rejected, match="NOT_FOUND"):
                await api.recover(actor(), rid)
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_run")
                assert not await one(cur, "SELECT 1 FROM runtime.rt_view")
            assert model.ainvoke.await_count == 1
            await storage.store.adelete(runs.RUNS, key)

    asyncio.run(check())


def test_edit_race_cannot_reuse_original_card_or_extend_deadline(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            a.registry = Registry(
                replace(a.registry.lookup("demo@1"), authorize_edit=lambda *_: True)
            )
            rid = (await a.direct(scope, request())).run_id
            old, ref, _ = await park(a, rid, "approval")
            edit = Decision(command_id=uuid4(), action="edit", wait_id=old, value_id=uuid4())
            approve = Decision(command_id=uuid4(), action="approve", wait_id=old, value_id=ref)
            edited, stale = await overlap(
                monkeypatch, a, b, a.decide(scope, rid, edit), b.decide(scope, rid, approve)
            )
            assert edited.seq == 3 and isinstance(stale, Rejected) and stale.code == "STALE_WAIT"
            snapshot = await b.snapshot(scope, rid)
            assert snapshot.wait_id != old and snapshot.choices == (edit.value_id,)
            async with a.transaction() as cur:
                await cur.execute("SELECT expires_at,started_by,next_job FROM runtime.rt_wait")
                waits = await cur.fetchall()
                assert len(waits) == 2 and waits[0]["expires_at"] == waits[1]["expires_at"]
                assert all(w["started_by"] is None and w["next_job"] is None for w in waits)
            new = Decision(
                command_id=uuid4(),
                action="approve",
                wait_id=snapshot.wait_id,
                value_id=edit.value_id,
            )
            assert (await b.decide(scope, rid, new)).seq == 4

    asyncio.run(check())


@pytest.mark.parametrize(
    "cause,expected",
    [
        ("unknown", "verification_pending"),
        ("executed_unknown", "verification_pending"),
        ("partial", "partial_failed"),
        ("interrupted", "failed"),
    ],
)
def test_terminal_progress_matches_the_original_effect(reopen, cause, expected):
    async def check():
        async with database(reopen) as (a, b):
            scope, rights, node = actor(), grant(), await activate(a)
            api = Views(b, lambda *_: rights)
            if cause == "interrupted":
                rid = (await a.direct(scope, request())).run_id
                ticket = await a.claim(node, 0, uuid4())
                assert await a.enter(ticket, uuid4())
                initial = await api.recover(scope, rid)
                await recover_one(b, ticket)
            else:
                ticket, handoff, report = await phone_call(a, node, scope)
                rid = ticket.run_id
                initial = await api.recover(scope, rid)
                if cause != "unknown":
                    assert await a.settle(ticket, handoff)
                    assert await a.release(ticket)
                if cause == "partial":
                    await receive(b, scope, event(report, "ALTERNATIVE"))
                    await receive(b, scope, event(report, "COMPLETED"))
                else:
                    async with a.transaction() as cur:
                        await cur.execute(
                            """UPDATE runtime.rt_external SET deadline=clock_timestamp(),
                          wake_at=clock_timestamp() WHERE call_id=%s""",
                            (report.call_id,),
                        )
                    await a.sweep()
            assert (await a.snapshot(scope, rid)).outcome == cause
            last = await api.recover(scope, rid, position(initial), replay=supported())
            assert last.through == 1 and last.events[0].status == last.status == expected
            assert last.events[0].kind == (
                "agent" if expected == "verification_pending" else "result"
            )
            assert (await api.recover(scope, rid)).status == expected

    asyncio.run(check())


def test_legacy_answer_wait_after_an_approval_does_not_request_approval_again(reopen, monkeypatch):
    model = script([call(amount=3)])
    use(monkeypatch, model, Bank().spec())

    async def check():
        async with database(reopen) as (a, _), reopen() as storage:
            rights = grant()
            api = Views(a, lambda *_: rights)
            run, row = await pending_record(storage)
            key = str(run.id)
            row["approval"]["status"] = "approved"
            row["clarification"] = (
                QuestionInput(question="어느 항목인가요?").prepare().model_dump(mode="json")
            )
            await storage.store.aput(runs.RUNS, key, row)
            assert (await api.recover(run.task.scope, run.id)).status == "waiting_clarification"
            row["clarification"]["expires_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
            await storage.store.aput(runs.RUNS, key, row)
            assert (await api.recover(run.task.scope, run.id)).status == "running"
            assert model.ainvoke.await_count == 1
            await storage.store.adelete(runs.RUNS, key)

    asyncio.run(check())


def test_legacy_expired_or_unavailable_question_is_not_restored(reopen, monkeypatch):
    model = script([question()])
    use(monkeypatch, model)

    async def check():
        async with database(reopen) as (a, _), reopen() as storage:
            run = start(storage)
            await run.worker
            assert run.pending_question
            await run.suspend()
            rid, scope = run.id, run.task.scope
            rights = grant(interactive=False)
            api = Views(a, lambda *_: rights)
            assert (await api.recover(scope, rid)).status == "running"
            rights = grant()
            assert (await api.recover(scope, rid)).status == "waiting_clarification"
            row = (await storage.store.aget(runs.RUNS, str(rid), refresh_ttl=False)).value
            row["clarification"]["expires_at"] = (
                datetime.now(UTC) - timedelta(seconds=1)
            ).isoformat()
            await storage.store.aput(runs.RUNS, str(rid), row)
            expired = await api.recover(scope, rid)
            assert expired.status == "running" and expired.wait_id is None
            assert model.ainvoke.await_count == 1
            await storage.store.adelete(runs.RUNS, str(rid))

    asyncio.run(check())


def test_withdrawn_card_is_hidden_and_reject_cannot_consume_it_but_cancel_still_works(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, rights = actor(), grant()
            api = Views(b, lambda *_: rights)
            rid = (await a.direct(scope, request())).run_id
            first = await api.recover(scope, rid)
            wait, ref, _ = await park(a, rid, "approval")
            b.registry = Registry(
                replace(b.registry.lookup("demo@1"), authorize=lambda *args: args[-1] != ref)
            )
            limited = await api.recover(scope, rid, position(first), replay=supported())
            assert limited.mode == "snapshot" and limited.view_id != first.view_id
            assert limited.status == "running" and not limited.wait_id and not limited.events
            reject = Decision(command_id=uuid4(), action="reject", wait_id=wait)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await b.decide(scope, rid, reject)
            assert (await a.snapshot(scope, rid)).wait_id == wait
            assert await b.status(scope, reject.command_id) is None
            await b.decide(scope, rid, cancel())
            assert (await a.snapshot(scope, rid)).outcome == "cancelled"

    asyncio.run(check())


def test_original_queue_schema_upgrades_without_assigning_history_to_a_screen(reopen):
    from pathlib import Path

    async def check():
        async with database(reopen) as (a, _), a.transaction() as cur:
            # 이전 설치와 같은 키 제약을 둔 거래 전용 임시표에서 실제 이관 SQL을 두 번 실행한다.
            await cur.execute("CREATE TEMP TABLE rt_run (run_id uuid PRIMARY KEY) ON COMMIT DROP")
            await cur.execute("""CREATE TEMP TABLE rt_event (
                run_id uuid REFERENCES pg_temp.rt_run ON DELETE CASCADE, seq bigint, event text NOT NULL,
                event_key text NOT NULL, UNIQUE(run_id,event_key), PRIMARY KEY(run_id,seq)
            ) ON COMMIT DROP""")
            rid = uuid4()
            await cur.execute("INSERT INTO pg_temp.rt_run VALUES (%s)", (rid,))
            await cur.execute(
                "INSERT INTO pg_temp.rt_event VALUES (%s,1,'accepted','queue:accepted:0')", (rid,)
            )
            migration = Path(views.__file__).with_suffix(".sql").read_text()
            for _ in range(2):
                for statement in migration.replace("runtime.", "pg_temp.").split(";"):
                    if statement.strip():
                        await cur.execute(statement)
            await cur.execute(
                """INSERT INTO pg_temp.rt_event(run_id,event_key,event,internal_seq,
                agent_sequence,sse_id,commit_revision) VALUES (%s,'agent:7','agent',1,7,2,2)""",
                (rid,),
            )
            await cur.execute("SELECT event_key,seq FROM pg_temp.rt_event ORDER BY seq")
            assert await cur.fetchall() == [
                {"event_key": "queue:accepted:0", "seq": 1},
                {"event_key": "agent:7", "seq": None},
            ]
            assert not await one(cur, "SELECT 1 FROM pg_temp.rt_view_event")
            for seq, key in ((1, "other"), (2, "queue:accepted:0")):
                with pytest.raises(psycopg.errors.UniqueViolation):
                    async with cur.connection.transaction():
                        await cur.execute(
                            """INSERT INTO pg_temp.rt_event(run_id,event_key,event,seq)
                            VALUES (%s,%s,'assigned',%s)""",
                            (rid, key, seq),
                        )

    asyncio.run(check())
