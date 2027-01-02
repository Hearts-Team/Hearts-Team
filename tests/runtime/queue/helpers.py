"""memory_lab에서 각 xdist 작업자에 따로 배정한 PostgreSQL만 사용한다."""

from contextlib import asynccontextmanager
from uuid import uuid4

from app.contracts import Action
from app.runtime.queue.commands import Done, Handler, Producer, Registry, Tool
from app.runtime.queue.jobs import JobQueue
from tools.memory_lab import db

from ..run_helpers import DATABASE


async def complete(work, access):
    return Done(result_id=uuid4())


def handlers(execute=complete, *, authorize=lambda *_: True, model=None):
    return Registry(
        Handler(
            "demo",
            1,
            frozenset({Producer.DIRECT, Producer.SCHEDULE}),
            execute,
            authorize,
            frozenset(Tool),
            change=True,
            model=model,
            action=lambda scope, task, op, ref: Action(
                scope=scope,
                task_id=task,
                operation_id=op,
                tool_name="demo",
                arguments={"ref": str(ref)},
            ),
        ),
        Handler("collect", 1, frozenset({Producer.READ}), execute, authorize),
    )


CLEAR_TIMEOUT = "30s"
CLEAR_TABLES = (
    "rt_feature_inbox",
    "rt_feature_reply",
    "rt_feature",
    "rt_signal",
    "rt_external",
    "rt_view_event",
    "rt_view",
    "rt_receipt",
    "rt_model_wait",
    "rt_follow",
    "rt_cancel",
    "rt_effect",
    "rt_dependency",
    "rt_wait",
    "rt_client_command",
    "rt_event",
    "rt_read",
    "rt_mock_line",
    "rt_kat_line",
    "rt_resource",
    "rt_ticket",
    "rt_run",
    "rt_task",
    "rt_instance",
    "rt_turn",
)
_CLEAR_STATEMENTS = (
    *(f"DELETE FROM runtime.{table}" for table in CLEAR_TABLES),
    "UPDATE runtime.rt_policy SET turn=0,dispatch=0",
)


async def clear(queue):
    # 병렬 워커 간 카탈로그·파일 경합을 피하려고 DELETE와 트랜잭션 로컬 타임아웃을 쓴다.
    async with queue.transaction() as cur:
        await cur.execute(f"SET LOCAL statement_timeout = '{CLEAR_TIMEOUT}'")
        for statement in _CLEAR_STATEMENTS:
            await cur.execute(statement)


@asynccontextmanager
async def database(reopen, registry=None):
    db.check_url(DATABASE)
    registry = registry or handlers()
    async with reopen() as left, reopen() as right:
        a, b = JobQueue(left.store.conn, registry), JobQueue(right.store.conn, registry)
        await a.setup()
        await clear(a)
        try:
            yield a, b
        finally:
            await clear(a)
