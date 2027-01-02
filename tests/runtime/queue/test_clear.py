"""Runtime Queue 테스트 정리 경로의 완전성과 statement_timeout 격리 검증."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.store import one

from .helpers import CLEAR_TABLES, CLEAR_TIMEOUT, clear, database, handlers

pytestmark = pytest.mark.runtime_db


async def _show_timeout(queue) -> str:
    async with queue.transaction() as cur:
        row = await one(cur, "SHOW statement_timeout")
        return row["statement_timeout"]


async def _seed_all_tables(queue):
    now = datetime.now(UTC)
    future = now + timedelta(minutes=30)
    user_id, assistant_id = uuid4(), uuid4()
    scope = Jsonb({"user_id": str(user_id), "assistant_id": str(assistant_id)})
    t1, t2 = uuid4(), uuid4()
    r1, r2 = uuid4(), uuid4()
    job1, job2 = uuid4(), uuid4()
    inst, claim = uuid4(), uuid4()
    call_bound, call_manual = uuid4(), uuid4()
    view_id, cmd_id, reply_event_id = uuid4(), uuid4(), uuid4()

    async with queue.transaction() as cur:
        await cur.execute(
            """
            INSERT INTO runtime.rt_task(task_id, owner, producer, source_key, request, handler)
            VALUES (%s, %s, 'direct', %s, %s, 'demo@1'),
                   (%s, %s, 'direct', %s, %s, 'demo@1')
            """,
            (t1, scope, str(uuid4()), Jsonb({}), t2, scope, str(uuid4()), Jsonb({})),
        )
        await cur.execute(
            "INSERT INTO runtime.rt_dependency(task_id, parent) VALUES (%s, %s)",
            (t2, t1),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_run(run_id, task_id, state, job_id, kind, lane, ready_at)
            VALUES (%s, %s, 'ready', %s, 'think', 'user', %s),
                   (%s, %s, 'ready', %s, 'think', 'user', %s)
            """,
            (r1, t1, job1, now, r2, t2, job2, now),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_follow(parent, child, kind, owner, request_id, reference)
            VALUES (%s, %s, 'retry', %s, %s, %s)
            """,
            (r1, r2, scope, uuid4(), uuid4()),
        )
        await cur.execute(
            "INSERT INTO runtime.rt_instance(instance_id, status, handlers) VALUES (%s, 'active', %s)",
            (inst, ["demo@1"]),
        )
        await cur.execute(
            "INSERT INTO runtime.rt_turn(lane, user_id, last_dispatch) VALUES ('user', %s, %s)",
            (str(user_id), now),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_ticket(
                claim_id, run_id, job_id, generation, kind, instance_id,
                worker_id, user_id, lane, dispatch, lease_until
            ) VALUES (%s, %s, %s, 1, 'think', %s, 0, %s, 'user', 1, %s)
            """,
            (claim, r1, job1, inst, str(user_id), future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_resource(call_id, claim_id, owner, tool)
            VALUES (%s, %s, %s, 'phone'),
                   (%s, NULL, %s, 'phone')
            """,
            (call_bound, claim, scope, call_manual, scope),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_mock_line(call_id, receipt_id, report_at, end_at)
            VALUES (%s, %s, %s, %s)
            """,
            (call_bound, uuid4(), now, future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_kat_line(call_id, reservation, allowed_until)
            VALUES (%s, %s, %s)
            """,
            (call_manual, uuid4(), future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_external(
                call_id, run_id, operation_id, dispatch_generation,
                deadline, retain_until, wake_at
            ) VALUES (%s, %s, %s, 1, %s, %s, %s)
            """,
            (call_bound, r1, uuid4(), future, future, future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_signal(event_id, call_id, receipt_id, value)
            VALUES (%s, %s, %s, 'COMPLETED')
            """,
            (uuid4(), call_bound, uuid4()),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_event(run_id, seq, event, event_key)
            VALUES (%s, 1, 'accepted', 'queue:accepted:1')
            """,
            (r1,),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_view(run_id, view_id, recipient, policy, interactive, expires_at)
            VALUES (%s, %s, %s, %s, true, %s)
            """,
            (r1, view_id, uuid4(), uuid4(), future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_view_event(run_id, view_id, seq, event_key)
            VALUES (%s, %s, 1, 'queue:accepted:1')
            """,
            (r1, view_id),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_receipt(
                owner, kind, key_id, evidence_id, run_id, state, expires_at
            ) VALUES (%s, 'request', %s, %s, %s, 'accepted', %s)
            """,
            (scope, uuid4(), uuid4(), r1, future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_model_wait(
                run_id, claim_id, model_call_id, decision_id, interrupt_id,
                receipt_id, admission, deadline, wake_at, remaining
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
            """,
            (r1, claim, uuid4(), uuid4(), uuid4(), uuid4(), Jsonb({}), future, future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_feature(
                command_id, run_id, claim_id, branch_id, reservation_id, envelope, deadline
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (cmd_id, r1, claim, uuid4(), uuid4(), Jsonb({}), future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_feature_reply(
                command_id, receipt_id, started_at, result, event_id
            ) VALUES (%s, %s, %s, %s, %s)
            """,
            (cmd_id, uuid4(), now, Jsonb({"ok": True}), reply_event_id),
        )
        await cur.execute(
            "INSERT INTO runtime.rt_feature_inbox(command_id, event_id) VALUES (%s, %s)",
            (cmd_id, reply_event_id),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_cancel(
                owner, request_id, run_id, goal_version, total, stopped, seq
            ) VALUES (%s, %s, %s, 1, 1, true, 1)
            """,
            (scope, uuid4(), r1),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_effect(operation_id, run_id, target, proof, state)
            VALUES (%s, %s, %s, %s, 'applied')
            """,
            (uuid4(), r1, uuid4(), uuid4()),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_wait(wait_id, run_id, reason, choices, expires_at)
            VALUES (%s, %s, 'question', %s, %s)
            """,
            (uuid4(), r1, [], future),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_client_command(owner, command_id, run_id, decision, seq)
            VALUES (%s, %s, %s, %s, 1)
            """,
            (scope, uuid4(), r1, Jsonb({})),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_read(
                owner, name, event_id, run_id, input_id, cursor_id, result_id
            ) VALUES (%s, 'collect', %s, %s, %s, %s, %s)
            """,
            (scope, uuid4(), r1, uuid4(), uuid4(), uuid4()),
        )
        await cur.execute("UPDATE runtime.rt_policy SET turn=7, dispatch=42")


async def _table_counts(queue) -> dict[str, int]:
    async with queue.transaction() as cur:
        counts = {}
        for table in CLEAR_TABLES:
            row = await one(cur, f"SELECT count(*) AS n FROM runtime.{table}")
            counts[table] = row["n"]
        return counts


def test_clear_empties_all_runtime_queue_tables_and_resets_policy(reopen):
    async def check():
        async with database(reopen) as (a, _):
            async with a.transaction() as cur:
                await cur.execute(
                    """
                    SELECT tablename FROM pg_tables
                    WHERE schemaname='runtime'
                      AND tablename LIKE 'rt\\_%' ESCAPE '\\'
                      AND tablename <> 'rt_policy'
                    ORDER BY tablename
                    """
                )
                db_tables = [row["tablename"] for row in await cur.fetchall()]
            assert len(CLEAR_TABLES) == len(set(CLEAR_TABLES))
            assert set(db_tables) == set(CLEAR_TABLES)

            await _seed_all_tables(a)
            before = await _table_counts(a)
            assert all(count >= 1 for count in before.values()), before

            await clear(a)
            await clear(a)

            after = await _table_counts(a)
            assert all(count == 0 for count in after.values()), after

            async with a.transaction() as cur:
                await cur.execute(
                    "SELECT name, turn, dispatch FROM runtime.rt_policy ORDER BY name"
                )
                assert await cur.fetchall() == [
                    {"name": "claim", "turn": 0, "dispatch": 0},
                    {"name": "submit", "turn": 0, "dispatch": 0},
                ]

    asyncio.run(check())


def test_clear_localizes_statement_timeout_on_commit_and_rollback(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            assert await _show_timeout(a) == "5s"
            assert await _show_timeout(b) == "5s"

            seen_inside = []
            original_tx = a.transaction

            @asynccontextmanager
            async def observe_tx():
                async with original_tx() as cur:
                    yield cur
                    row = await one(cur, "SHOW statement_timeout")
                    seen_inside.append(row["statement_timeout"])
                    assert await _show_timeout(b) == "5s"

            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", observe_tx)
                await clear(a)

            assert seen_inside == [CLEAR_TIMEOUT]
            assert await _show_timeout(a) == "5s"
            assert await _show_timeout(b) == "5s"

            @asynccontextmanager
            async def failing_tx():
                async with original_tx() as cur:
                    yield cur
                    row = await one(cur, "SHOW statement_timeout")
                    assert row["statement_timeout"] == CLEAR_TIMEOUT
                    raise RuntimeError("injected rollback")

            await _seed_all_tables(a)
            with monkeypatch.context() as patch:
                patch.setattr(a, "transaction", failing_tx)
                with pytest.raises(RuntimeError, match="injected rollback"):
                    await clear(a)

            assert await _show_timeout(a) == "5s"
            assert await _show_timeout(b) == "5s"
            assert all(count >= 1 for count in (await _table_counts(a)).values())
            await clear(a)
            assert all(count == 0 for count in (await _table_counts(a)).values())

    asyncio.run(check())


def test_database_finally_clears_after_exception(reopen):
    async def check():
        with pytest.raises(RuntimeError, match="body boom"):
            async with database(reopen) as (a, _):
                await _seed_all_tables(a)
                raise RuntimeError("body boom")

        async with reopen() as storage:
            queue = JobQueue(storage.store.conn, handlers())
            assert all(count == 0 for count in (await _table_counts(queue)).values())

    asyncio.run(check())
