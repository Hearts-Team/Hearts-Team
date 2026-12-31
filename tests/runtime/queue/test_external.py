"""실제 전화 없이 수신함·통화 자리·원 결과 확인 Job의 거래 경계를 검사한다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from app.runtime.queue.commands import Done, External, Rejected, Tool
from app.runtime.queue.external import Signal, evidence, receive
from app.runtime.queue.resources import start_tool
from app.runtime.queue.store import one

from .helpers import database
from .test_resources import activate, actor, prepare, slot
from .test_store import cancel, interrupt_write

pytestmark = pytest.mark.runtime_db


async def call(queue, node, scope):
    run_id = await prepare(queue, node, scope, Tool.PHONE)
    ticket = await queue.claim(node, 0, uuid4())
    assert ticket.run_id == run_id and ticket.kind == "change"
    _, work = await queue.enter(ticket, uuid4())
    call_id = await start_tool(queue, ticket)
    handoff = External(call_id=call_id, receipt_id=uuid4(), checkpoint_id=uuid4())
    report = Signal(
        event_id=uuid4(),
        call_id=call_id,
        operation_id=work.operation_id,
        generation=ticket.generation,
        receipt_id=handoff.receipt_id,
        value="CONFIRMED",
    )
    return ticket, handoff, report


def event(report, value):
    return report.model_copy(update={"event_id": uuid4(), "value": value})


@pytest.mark.parametrize(
    "status,outcome",
    [
        ("FAILED", "executed_unknown"),
        ("CANCELED", "executed_unknown"),
        ("NO_ANSWER", "failed"),
        ("BUSY", "failed"),
        ("REJECTED", "failed"),
        ("NOT_DIALED", "failed"),
    ],
)
def test_end_without_report_releases_line_but_never_redials(reopen, status, outcome):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, origin = await call(a, node, scope)
            assert await a.settle(ticket, handoff)
            assert await a.release(ticket)
            ended = event(origin, status)
            assert await receive(b, scope, ended) == "stored"
            assert await receive(a, scope, ended) == "duplicate"
            assert (await slot(b, ticket))["proof_id"] == ended.event_id
            assert (await a.snapshot(scope, ticket.run_id)).outcome == outcome
            assert not await b.claim(node, 1, uuid4())

    asyncio.run(check())


def test_inconsistent_no_dial_proof_does_not_release_line(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            assert await receive(b, scope, report) == "stored"
            assert await receive(b, scope, event(report, "NOT_DIALED")) == "stored"
            assert await a.settle(ticket, handoff)
            assert await a.release(ticket)
            assert (await b.snapshot(scope, ticket.run_id)).outcome == "executed_unknown"
            assert (await evidence(b, scope, report.operation_id))["conflict"]
            assert not (await slot(b, ticket))["closed_at"]
            assert not await a.claim(node, 0, uuid4())

    asyncio.run(check())


async def wait_row(queue, ticket):
    async with queue.transaction() as cur:
        return await one(cur, "SELECT * FROM runtime.rt_external WHERE run_id=%s", (ticket.run_id,))


def test_early_signals_need_receipt_and_verify_cannot_dial_again(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            wrong = scope.model_copy(update={"account_id": uuid4()})
            assert await evidence(b, wrong, report.operation_id) is None
            for actor_scope, signal in (
                (wrong, report),
                (scope, report.model_copy(update={"operation_id": uuid4()})),
                (scope, report.model_copy(update={"generation": ticket.generation + 1})),
            ):
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await receive(b, actor_scope, signal)
            ended = event(report, "COMPLETED")
            assert await receive(b, scope, report) == "stored"
            assert await receive(b, scope, ended) == "stored"
            assert (await slot(a, ticket))["closed_at"] is None
            assert (await a.snapshot(scope, ticket.run_id)).state == "busy"
            assert await a.settle(ticket, handoff)
            assert (await slot(b, ticket))["proof_id"] == ended.event_id
            assert (await b.snapshot(scope, ticket.run_id)).state == "ready"
            # 배정 시점은 원 Worker의 실제 반납 이후다.
            assert not await b.claim(node, 1, uuid4())
            assert await a.release(ticket)
            follow = await b.claim(node, 1, uuid4())
            assert follow.kind == "verify" and follow.job_id != ticket.job_id
            _, work = await b.enter(follow, uuid4())
            assert work.operation_id == report.operation_id
            assert work.checkpoint_id == handoff.checkpoint_id
            assert (await evidence(b, scope, work.operation_id))["report_id"] == report.event_id
            with pytest.raises(Rejected, match="TOOL_DENIED"):
                await start_tool(a, follow)
            assert await b.settle(follow, Done(result_id=uuid4()))
            assert await b.release(follow)
            assert await receive(a, scope, event(report, report.value)) == "stored"
            assert await receive(b, scope, ended) == "duplicate"
            assert not await b.claim(node, 1, uuid4())
            events = await b.events(scope, ticket.run_id)
            assert [row["event"] for row in events].count("external_ready") == 1
            assert (await b.snapshot(scope, ticket.run_id)).outcome == "succeeded"

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_signal_rollback_and_reply_loss_do_not_skip_or_duplicate_resume(
    reopen, monkeypatch, committed
):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            assert await a.settle(ticket, handoff)
            assert await a.release(ticket)
            assert (await b.snapshot(scope, ticket.run_id)).reason == "external"
            assert await receive(a, scope, report) == "stored"
            assert not (await slot(b, ticket))["closed_at"]
            ended = event(report, "COMPLETED")
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="SIGNAL_UNCONFIRMED"):
                    await receive(a, scope, ended)
            saved = await wait_row(b, ticket)
            assert bool(saved["next_job"]) is committed
            assert bool((await slot(b, ticket))["closed_at"]) is committed
            replies = await asyncio.gather(*(receive(q, scope, ended) for q in (a, b)))
            assert replies.count("stored") == int(not committed)
            assert (await wait_row(a, ticket))["consumed"] == "verify"
            assert (await slot(a, ticket))["proof_id"] == ended.event_id
            events = await b.events(scope, ticket.run_id)
            assert [row["event"] for row in events].count("external_ready") == 1

    asyncio.run(check())


@pytest.mark.parametrize("cause", ["cancel", "deadline", "no_receipt"])
def test_late_end_releases_only_the_original_call_without_restarting(reopen, cause):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            if cause != "no_receipt":
                assert await a.settle(ticket, handoff)
                assert await a.release(ticket)
            if cause == "cancel":
                await b.decide(scope, ticket.run_id, cancel())
            else:
                async with b.transaction() as cur:
                    await cur.execute(
                        """
                        UPDATE runtime.rt_external SET deadline=clock_timestamp(), wake_at=clock_timestamp()
                        WHERE call_id=%s
                        """,
                        (report.call_id,),
                    )
                await asyncio.gather(a.sweep(), b.sweep())
            before = await a.snapshot(scope, ticket.run_id)
            assert (
                before.outcome
                == {"cancel": "cancelled", "deadline": "executed_unknown", "no_receipt": "unknown"}[
                    cause
                ]
            )
            assert not (await slot(b, ticket))["closed_at"]
            if cause == "no_receipt":
                assert not await a.settle(ticket, handoff)
                assert await a.release(ticket)
            other, _, _ = await call(b, node, actor())
            assert await receive(a, scope, event(report, "COMPLETED")) == "stored"
            assert await a.snapshot(scope, ticket.run_id) == before
            assert bool((await slot(a, ticket))["closed_at"]) is (cause != "no_receipt")
            assert not (await slot(a, other))["closed_at"]
            assert not (await wait_row(b, ticket))["next_job"]
            assert not await b.claim(node, 1, uuid4())
            if cause != "no_receipt":
                assert await a.prune(datetime.now(UTC) + timedelta(seconds=1)) >= 1
                assert await evidence(b, scope, report.operation_id) is None

    asyncio.run(check())


@pytest.mark.parametrize("same_id", [True, False])
def test_conflicting_report_never_confirms_success(reopen, same_id):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            assert await a.settle(ticket, handoff)
            assert await a.release(ticket)
            with pytest.raises(Rejected, match="RECEIPT_MISMATCH"):
                await receive(a, scope, report.model_copy(update={"receipt_id": uuid4()}))
            assert await receive(b, scope, report) == "stored"
            other = event(report, "DECLINED")
            if same_id:
                other = other.model_copy(update={"event_id": report.event_id})
            assert await receive(a, scope, other) == ("conflict" if same_id else "stored")
            assert (await b.snapshot(scope, ticket.run_id)).outcome == "executed_unknown"
            assert not (await slot(b, ticket))["closed_at"]
            assert await receive(a, scope, event(report, "COMPLETED")) == "stored"
            assert (await slot(a, ticket))["closed_at"]
            assert not await b.claim(node, 0, uuid4())
            state = await evidence(b, scope, report.operation_id)
            assert state["conflict"] and not state["report_id"]

    asyncio.run(check())


def test_duplicate_end_does_not_extend_report_grace_period(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            assert await a.settle(ticket, handoff)
            assert await a.release(ticket)
            assert await receive(a, scope, event(report, "COMPLETED")) == "stored"
            assert (await b.snapshot(scope, ticket.run_id)).state == "waiting"
            assert (await slot(b, ticket))["closed_at"]
            async with b.transaction() as cur:
                await cur.execute(
                    """
                    UPDATE runtime.rt_signal SET received_at=clock_timestamp()-interval '5 seconds'
                    WHERE call_id=%s
                    """,
                    (report.call_id,),
                )
            assert await receive(b, scope, event(report, "COMPLETED")) == "stored"
            assert await receive(a, scope, report) == "stored"
            assert (await b.snapshot(scope, ticket.run_id)).outcome == "executed_unknown"
            assert not (await wait_row(b, ticket))["next_job"]

    asyncio.run(check())


def test_recovery_attaches_only_the_original_call_and_does_not_repeat_delivery(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            assert await receive(b, scope, report) == "stored"
            assert await b.confirm_exit(node, uuid4())
            async with b.transaction() as cur:
                await cur.execute(
                    "UPDATE runtime.rt_ticket SET lease_until=clock_timestamp() WHERE claim_id=%s",
                    (ticket.claim_id,),
                )
            assert sum(await asyncio.gather(a.recover(), b.recover())) == 1
            assert not await a.settle(ticket, handoff)
            new = await activate(b)
            recovery = await b.claim(new, 0, uuid4())
            assert recovery.kind == "verify"
            _, work = await b.enter(recovery, uuid4())
            assert work.operation_id == report.operation_id
            assert await b.settle(recovery, handoff)
            row = await wait_row(a, ticket)
            assert row["dispatch_generation"] == ticket.generation
            assert row["bound_generation"] == recovery.generation
            assert not (await slot(a, ticket))["closed_at"]
            assert await b.release(recovery)
            assert await receive(a, scope, event(report, "COMPLETED")) == "stored"
            verify = await b.claim(new, 1, uuid4())
            assert verify.kind == "verify" and verify.generation > recovery.generation
            # 상충 보고가 들어오면 대기에서 넘어간 확인 Job도 성공을 확정할 수 없다.
            assert await b.enter(verify, uuid4())
            assert await receive(a, scope, event(report, "DECLINED")) == "stored"
            assert not await b.settle(verify, Done(result_id=uuid4()))
            assert (await a.snapshot(scope, ticket.run_id)).outcome == "executed_unknown"
            assert await b.release(verify)
            assert not await b.claim(new, 2, uuid4())

    asyncio.run(check())


def test_only_one_operation_can_bind_a_receipt_and_only_its_line_can_close(reopen):
    async def check():
        async with database(reopen) as (a, b):
            users = actor(), actor()
            calls = [
                await call(queue, await activate(queue), user)
                for queue, user in zip((a, b), users, strict=True)
            ]
            receipt = uuid4()
            assert all(
                await asyncio.gather(
                    *(
                        queue.settle(ticket, handoff.model_copy(update={"receipt_id": receipt}))
                        for queue, (ticket, handoff, _) in zip((a, b), calls, strict=True)
                    )
                )
            )
            accepted = 0
            for user, (ticket, _, report) in zip(users, calls, strict=True):
                assert await a.release(ticket)
                before = await b.snapshot(user, ticket.run_id)
                proof = event(report, "NOT_DIALED").model_copy(update={"receipt_id": receipt})
                assert await receive(a, user, proof) == "stored"
                after = await b.snapshot(user, ticket.run_id)
                if before.reason == "external":
                    accepted += 1
                    assert after.outcome == "failed"
                    assert (await slot(b, ticket))["proof_id"] == proof.event_id
                else:
                    assert before.outcome == "unconfirmed" and after == before
                    assert not (await slot(b, ticket))["closed_at"]
                assert not (await wait_row(a, ticket))["next_job"]
            assert accepted == 1

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_receipt_and_wait_commit_together_after_early_end(reopen, monkeypatch, committed):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            ticket, handoff, report = await call(a, node, scope)
            ended = event(report, "COMPLETED")
            assert await receive(b, scope, ended) == "stored"
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(psycopg.OperationalError):
                    await a.settle(ticket, handoff)
            state = await b.snapshot(scope, ticket.run_id)
            assert state.state == ("waiting" if committed else "busy")
            assert bool((await wait_row(b, ticket))["receipt_id"]) is committed
            assert bool((await slot(b, ticket))["closed_at"]) is committed
            assert await b.settle(ticket, handoff) is not committed
            assert await b.release(ticket)
            events = await a.events(scope, ticket.run_id)
            assert [row["event"] for row in events].count("external") == 1
            assert (await slot(a, ticket))["proof_id"] == ended.event_id

    asyncio.run(check())
