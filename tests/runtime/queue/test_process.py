"""다른 프로세스의 미반납 티켓과 배정 차례, 잠긴 후보를 건너뛰는 비용."""

import asyncio
import multiprocessing
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import uuid4

import pytest
from psycopg_pool import AsyncConnectionPool

from app.contracts import Scope
from app.runtime.queue.commands import Done, Request
from app.runtime.queue.jobs import PICK, JobQueue
from app.runtime.queue.store import one
from tools.memory_lab import db

from ..run_helpers import DATABASE
from .helpers import database, handlers

pytestmark = pytest.mark.runtime_db


async def submit(queue, *, background=False):
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    request = Request(name="demo", input_id=uuid4())
    if background:
        return await queue.scheduled(scope, request, uuid4(), datetime.now(UTC) - timedelta(days=1))
    return await queue.direct(scope, request)


async def activate(queue):
    instance = await queue.register()
    await queue.transition(instance, "active")
    return instance


def claim_in_child(url):
    """부모의 연결과 이벤트 루프를 물려받지 않고 같은 시험 DB에서 두 자리를 시도한다."""
    db.check_url(url, db.TEST_URL)

    async def run():
        async with AsyncConnectionPool(url, min_size=1, max_size=1, open=False) as pool:
            queue = JobQueue(pool, handlers())
            instance = await activate(queue)
            for worker in range(2):
                await queue.claim(instance, worker, uuid4())
            # 인계 전에 프로세스가 종료되어도 이미 확정한 티켓은 남아야 한다.

    asyncio.run(run())


async def start_other_process():
    process = multiprocessing.get_context("spawn").Process(target=claim_in_child, args=(DATABASE,))
    process.start()
    try:
        await asyncio.to_thread(process.join, 30)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def test_eight_slots_and_contested_turn_survive_a_process_restart(reopen):
    async def check():
        async with database(reopen) as (a, observer):
            users = [await submit(a) for _ in range(8)]
            scheduled = [await submit(a, background=True) for _ in range(3)]
            here = await activate(a)
            held = []
            for worker in range(5):
                ticket = await a.claim(here, worker, uuid4())
                assert await a.enter(ticket, uuid4())
                assert await a.settle(ticket, Done(result_id=uuid4()))
                held.append(ticket)

            # 5개는 결과 저장 뒤 정리 중이다. B가 6·7번을 선점하고 종료한다.
            await start_other_process()
            async with observer.transaction() as cur:
                assert await one(
                    cur, "SELECT dispatch,turn FROM runtime.rt_policy WHERE name='claim'"
                ) == {"dispatch": 7, "turn": 3}

            # 새 기동에는 8번 배경 차례 하나만 남는다.
            await start_other_process()
            assert await a.claim(here, 5, uuid4()) is None
            async with observer.transaction() as cur:
                await cur.execute(
                    """SELECT dispatch,instance_id,run_id,settled FROM runtime.rt_ticket
                       WHERE NOT released ORDER BY dispatch"""
                )
                rows = await cur.fetchall()
            assert [row["dispatch"] for row in rows] == list(range(1, 9))
            assert [row["settled"] for row in rows] == [True] * 5 + [False] * 3
            instances = [row["instance_id"] for row in rows]
            assert instances[:5] == [here] * 5
            assert instances[5] == instances[6]
            assert len(set(instances)) == 3
            expected = [*users[:3], scheduled[0], *users[3:6], scheduled[1]]
            assert [row["run_id"] for row in rows] == [run.run_id for run in expected]

            assert await a.release(held[0])
            assert (await a.claim(here, 0, uuid4())).run_id == users[6].run_id
            assert await a.claim(here, 5, uuid4()) is None
            async with observer.transaction() as cur:
                assert await one(
                    cur, "SELECT dispatch,turn FROM runtime.rt_policy WHERE name='claim'"
                ) == {"dispatch": 9, "turn": 1}

    asyncio.run(check())


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def test_pick_plan_with_31_locked_candidates(reopen, record_property):
    """단일 시험 DB 표본이다. 특정 실행 계획이나 CI 장비의 속도를 고정하지 않는다."""

    async def check():
        async with database(reopen) as (locker, queue):
            instance = await activate(queue)
            runs = [await submit(queue) for _ in range(32)]
            async with locker.transaction() as locks:
                await locks.execute(
                    "SELECT run_id FROM runtime.rt_run WHERE run_id<>%s FOR UPDATE",
                    (runs[-1].run_id,),
                )
                assert len(await locks.fetchall()) == 31
                async with queue.transaction() as cur:
                    row = await one(
                        cur,
                        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + PICK,
                        ("user", queue.registry.keys(), [], None),
                    )
                    report = row["QUERY PLAN"][0]
                start = perf_counter()
                ticket = await queue.claim(instance, 0, uuid4())
                claim_ms = (perf_counter() - start) * 1000
                assert ticket.run_id == runs[-1].run_id

            plan = report["Plan"]
            assert plan["Actual Rows"] == 1
            nodes = list(plan_nodes(plan))
            # PostgreSQL의 각 노드 행 수는 루프당 평균이므로 검사한 테이블 행의 근삿값이다.
            base_rows = sum(
                (
                    n["Actual Rows"]
                    + n.get("Rows Removed by Filter", 0)
                    + n.get("Rows Removed by Index Recheck", 0)
                )
                * n["Actual Loops"]
                for n in nodes
                if "Relation Name" in n
            )
            assert base_rows >= 32
            metrics = {
                "base_scan_rows_estimate": base_rows,
                "sort_nodes": sum(
                    n["Node Type"] in {"Sort", "Incremental Sort"} and n["Actual Loops"] > 0
                    for n in nodes
                ),
                "temp_blocks_written": plan["Temp Written Blocks"],
                "pick_execution_ms": report["Execution Time"],
                "claim_ms": round(claim_ms, 3),
            }
            for name, value in metrics.items():
                record_property(name, value)
            print("JobQueue, 31 of 32 rows locked", metrics)

    asyncio.run(check())
