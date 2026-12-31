"""인계 원본이 손상되면 그 판단만 차단한다. 실제 Gateway는 사용하지 않는다."""

import asyncio
from uuid import uuid4

import pytest

from app.runtime.queue.commands import Rejected
from app.runtime.queue.model_wait import reconcile, resume

from .helpers import database
from .test_jobs import request
from .test_model_wait import Memory, pause, registered, start

pytestmark = pytest.mark.runtime_db


@pytest.mark.parametrize(
    "path",
    [
        ["receipt_id"],
        ["origin", "pause", "model_call_id"],
        ["origin", "pause", "decision_id"],
        ["origin", "ticket", "job_id"],
    ],
)
def test_changed_confirmation_cannot_authorize_a_resume(reopen, path):
    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            scope, first, outcome = await start(a, adapter)
            assert await a.settle(first, outcome)
            assert await a.release(first)
            async with b.transaction() as cur:
                await cur.execute(
                    """UPDATE runtime.rt_model_wait
                       SET confirmed=jsonb_set(confirmed,%s::text[],to_jsonb(%s::uuid),false)
                       WHERE run_id=%s AND consumed='ready'""",
                    (["completion", "admission", *path], uuid4(), first.run_id),
                )
                assert cur.rowcount == 1
            assert not await reconcile(b, scope, first.run_id, outcome.model_call_id)
            new = await b.claim(first.instance_id, 0, uuid4())
            assert new and not await b.enter(new, uuid4())
            assert await b.release(new)
            assert (await a.snapshot(scope, first.run_id)).outcome == "forbidden"
            assert adapter.admits == adapter.inspections == 1

    asyncio.run(check())


def test_broken_confirmation_after_entry_is_not_returned_to_worker(reopen):
    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            _, first, outcome = await start(a, adapter)
            assert await a.settle(first, outcome)
            assert await a.release(first)
            new = await a.claim(first.instance_id, 0, uuid4())
            assert await a.enter(new, uuid4())
            async with b.transaction() as cur:
                await cur.execute(
                    "UPDATE runtime.rt_model_wait SET confirmed='{}'::jsonb WHERE next_job=%s",
                    (new.job_id,),
                )
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await resume(a, new)
            assert adapter.admits == adapter.inspections == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "path",
    [
        ["origin"],
        ["receipt_id"],
        ["origin", "pause", "model_call_id"],
        ["origin", "ticket", "claim_id"],
        ["origin", "ticket", "job_id"],
    ],
)
def test_sweep_isolates_a_broken_admission_and_continues_the_other_run(reopen, path):
    async def check():
        adapter = Memory()
        async with database(reopen, registered(adapter)) as (a, b):
            scope, first, outcome = await start(a, adapter)
            assert await a.settle(first, outcome)
            assert await a.release(first)
            other = await a.direct(scope, request())
            second = await a.claim(first.instance_id, 0, uuid4())
            assert await a.enter(second, uuid4())
            assert await a.settle(second, pause())
            assert await a.release(second)
            adapter.ready = True
            async with b.transaction() as cur:
                await cur.execute(
                    """UPDATE runtime.rt_model_wait SET wake_at=clock_timestamp()-interval '1 second',
                       admission=jsonb_set(admission,%s::text[],to_jsonb(%s::uuid),false)
                       WHERE run_id=%s""",
                    (path, uuid4(), first.run_id),
                )
                await cur.execute(
                    "UPDATE runtime.rt_model_wait SET wake_at=clock_timestamp() WHERE run_id=%s",
                    (other.run_id,),
                )
            await b.sweep()
            assert (await a.snapshot(scope, first.run_id)).outcome == "unconfirmed"
            assert (await a.snapshot(scope, other.run_id)).state == "ready"
            assert adapter.admits == 2 and adapter.inspections == 3
            new = await a.claim(first.instance_id, 0, uuid4())
            assert new.run_id == other.run_id and await a.enter(new, uuid4())
            assert await resume(a, new) == adapter.memory

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["job", "missing", "run"])
def test_lost_resume_link_cannot_turn_a_continuation_into_a_fresh_think(reopen, fault):
    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            scope, first, outcome = await start(a, adapter)
            assert await a.settle(first, outcome)
            assert await a.release(first)
            job = await reconcile(b, scope, first.run_id, outcome.model_call_id)
            assert job
            async with b.transaction() as cur:
                if fault == "job":
                    await cur.execute(
                        "UPDATE runtime.rt_model_wait SET next_job=%s WHERE next_job=%s",
                        (uuid4(), job),
                    )
                elif fault == "run":
                    await cur.execute(
                        "UPDATE runtime.rt_run SET resume_call_id=NULL WHERE job_id=%s", (job,)
                    )
                else:
                    await cur.execute("DELETE FROM runtime.rt_model_wait WHERE next_job=%s", (job,))
                assert cur.rowcount == 1
            assert not await reconcile(b, scope, first.run_id, outcome.model_call_id)
            new = await a.claim(first.instance_id, 0, uuid4())
            assert new.job_id == job and not await b.enter(new, uuid4())
            assert await b.release(new)
            assert (await a.snapshot(scope, first.run_id)).outcome == "forbidden"
            assert adapter.admits == adapter.inspections == 1

    asyncio.run(check())


def test_only_the_exact_successor_requires_the_model_result(reopen):
    from app.runtime.queue.commands import Next

    async def check():
        adapter = Memory()
        adapter.ready = True
        async with database(reopen, registered(adapter)) as (a, b):
            scope, first, outcome = await start(a, adapter)
            assert await a.settle(first, outcome)
            assert await a.release(first)
            second = await b.claim(first.instance_id, 0, uuid4())
            _, resumed = await b.enter(second, uuid4())
            assert resumed.model_result_id == adapter.memory.result_id
            assert await b.settle(second, Next(checkpoint_id=uuid4()))
            assert await b.release(second)
            assert not await reconcile(a, scope, first.run_id, outcome.model_call_id)
            third = await a.claim(first.instance_id, 0, uuid4())
            _, regular = await a.enter(third, uuid4())
            assert regular.model_result_id is None
            assert adapter.admits == adapter.inspections == 1

    asyncio.run(check())
