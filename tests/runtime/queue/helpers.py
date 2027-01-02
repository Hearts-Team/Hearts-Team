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


async def clear(queue):
    async with queue.transaction() as cur:
        await cur.execute("""
            TRUNCATE runtime.rt_feature,runtime.rt_feature_reply,runtime.rt_feature_inbox,
                runtime.rt_external,runtime.rt_signal,runtime.rt_cancel,
                runtime.rt_view_event,runtime.rt_view,runtime.rt_receipt,runtime.rt_model_wait,
                runtime.rt_follow,runtime.rt_effect,
                runtime.rt_dependency, runtime.rt_wait, runtime.rt_client_command,
                runtime.rt_event, runtime.rt_read, runtime.rt_resource, runtime.rt_ticket,
                runtime.rt_run, runtime.rt_task, runtime.rt_instance, runtime.rt_turn
            """)
        await cur.execute("UPDATE runtime.rt_policy SET turn=0,dispatch=0")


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
