"""첫 시작, 실제 전송, 원 결과 확인과 재요청은 서로 다른 횟수로 센다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest

from app.contracts import ToolResult
from app.contracts.interfaces import ExecutionClaim
from app.memory.idempotency import PersistentOperationStore, delete_expired_operations
from app.runtime.queue.commands import (
    Decision,
    Done,
    Effect,
    Next,
    Producer,
    Registry,
    Rejected,
    Tool,
    Unconfirmed,
    Wait,
)
from app.runtime.queue.control import effects, retry, revise
from app.runtime.queue.resources import start_change, start_tool
from app.runtime.queue.store import one

from .helpers import database, handlers
from .test_control import approval
from .test_jobs import activate, actor, request
from .test_pool import running, until
from .test_recovery import recover_one
from .test_resources import deadline, prepare
from .test_store import interrupt_write, park
from .test_transactions import overlap

pytestmark = pytest.mark.runtime_db


@pytest.mark.parametrize("existing", [False, True])
def test_pool_reconciles_rolled_back_start_with_original_operation(reopen, monkeypatch, existing):
    async def check():
        looked_up = []
        sends = []
        original = handlers().lookup("demo@1")

        async def execute(work, access):
            if work.ticket.kind == "think":
                return Done(result_id=uuid4())
            if existing:
                action = original.action(work.scope, work.task_id, work.operation_id, work.value_id)
                await PersistentOperationStore(b.pool).try_claim(action)
            sends.append(await access.start_change())
            return Done(result_id=uuid4())

        async def verify(work):
            looked_up.append(work.operation_id)
            return Unconfirmed()

        spec = replace(original, execute=execute, verify=verify)
        async with database(reopen, Registry(spec)) as (a, b):
            scope, node = actor(), await activate(b)
            run, decision = await approval(b, scope, node, request())
            await b.decide(scope, run.run_id, decision)
            if not existing:
                original_claim = PersistentOperationStore.try_claim_in_tx

                async def rollback(conn, action):
                    await original_claim(conn, action)
                    raise psycopg.OperationalError("before commit")

                monkeypatch.setattr(
                    PersistentOperationStore, "try_claim_in_tx", staticmethod(rollback)
                )
            async with running(a):
                view = await until(b, scope, run, "ended")
                assert view.outcome == ("unconfirmed" if existing else "not_started")
                peer = await b.direct(scope, request())
                assert (await until(b, scope, peer, "ended")).outcome == "succeeded"
            assert not sends and len(looked_up) == int(existing)
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE NOT released")

    asyncio.run(check())


async def approved(queue, who, node):
    run, command = await approval(queue, who, node, request())
    await queue.decide(who, run.run_id, command)
    ticket = await queue.claim(node, 0, uuid4())
    spec, work = await queue.enter(ticket, uuid4())
    return work, spec.action(who, work.task_id, work.operation_id, work.value_id)


@pytest.mark.parametrize("committed", [False, True])
def test_first_start_rollback_or_missing_reply_does_not_authorize_a_second_send(
    reopen, monkeypatch, committed
):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            work, action = await approved(a, scope, node)
            ticket = work.ticket
            store = PersistentOperationStore(b.pool)
            sent = []
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="START_UNCONFIRMED"):
                    sent.append(await start_change(a, ticket))
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    "SELECT started_by,started_at FROM runtime.rt_wait WHERE next_job=%s",
                    (ticket.job_id,),
                )
            assert row["started_by"] == (ticket.claim_id if committed else None)
            assert bool(row["started_at"]) == committed
            assert await store.lookup(action) == ("in_progress" if committed else None)
            if committed:
                with pytest.raises(Rejected, match="CHANGE_UNAVAILABLE"):
                    sent.append(await start_change(b, ticket))
            await recover_one(b, ticket)
            assert not sent
            node = await activate(b)
            follow = await b.claim(node, 0, uuid4())
            if not committed:
                assert not follow
                assert (await b.snapshot(scope, ticket.run_id)).outcome == "not_started"
                return
            assert follow.kind == "verify"
            _, check_work = await b.enter(follow, uuid4())
            assert check_work.operation_id == action.operation_id
            for call in (start_change, start_tool):
                with pytest.raises(Rejected):
                    await call(b, follow)
            assert await b.settle(follow, Next(checkpoint_id=uuid4()))
            assert await b.release(follow)
            assert not await a.claim(node, 1, uuid4())
            assert (await a.snapshot(scope, ticket.run_id)).outcome == "unconfirmed"

    asyncio.run(check())


def test_one_first_claim_survives_sweep_and_cannot_be_reconstructed(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            work, action = await approved(a, scope, node)
            ticket = work.ticket
            replies = await asyncio.gather(
                start_change(a, ticket), start_change(b, ticket), return_exceptions=True
            )
            assert sum(isinstance(r, ExecutionClaim) for r in replies) == 1
            assert (
                sum(isinstance(r, Rejected) and r.code == "CHANGE_UNAVAILABLE" for r in replies)
                == 1
            )
            store = PersistentOperationStore(b.pool)
            async with a.transaction() as cur:
                await cur.execute(
                    """UPDATE runtime.operation_store SET updated_at=clock_timestamp()-interval '1 day',
                    result_submitted=true WHERE operation_id=%s""",
                    (work.operation_id,),
                )
                await delete_expired_operations(cur.connection)
            assert await store.try_claim(action) == "in_progress"
            assert await a.settle(ticket, Unconfirmed())
            assert await a.release(ticket)
            next_ticket = await b.claim(node, 1, uuid4())
            assert next_ticket.kind == "verify" and next_ticket.job_id != ticket.job_id
            assert not await b.claim(node, 2, uuid4())
            assert await b.enter(next_ticket, uuid4())
            async with a.transaction() as cur:
                assert await one(
                    cur,
                    """SELECT 1 FROM runtime.rt_run r JOIN runtime.rt_wait w USING(run_id)
                    WHERE r.run_id=%s AND r.start_before=w.approved_at+interval '2 hours'""",
                    (ticket.run_id,),
                )
                await cur.execute(
                    "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                    (ticket.run_id,),
                )
            with pytest.raises(Rejected, match="EXPIRED"):
                await b.check(next_ticket)

    asyncio.run(check())


@pytest.mark.parametrize("reason", ["argument", "revoked", "cancelled"])
def test_latest_approval_scope_and_final_action_are_rechecked_after_entry(reopen, reason):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            work, action = await approved(a, scope, node)
            spec = a.registry.lookup("demo@1")
            if reason == "argument":
                spec = replace(
                    spec,
                    action=lambda *_: action.model_copy(update={"arguments": {"changed": True}}),
                )
            elif reason == "revoked":
                spec = replace(spec, authorize=lambda *_: False)
            else:
                await b.decide(
                    scope, work.ticket.run_id, Decision(command_id=uuid4(), action="cancel")
                )
            a.registry = Registry(spec)
            with pytest.raises(Rejected):
                await start_change(a, work.ticket)
            assert await PersistentOperationStore(b.pool).lookup(action) is None
            async with b.transaction() as cur:
                assert not await one(
                    cur, "SELECT 1 FROM runtime.rt_wait WHERE started_by IS NOT NULL"
                )

    asyncio.run(check())


@pytest.mark.parametrize("other", ["unknown", "not_sent"])
def test_only_proven_unsent_targets_get_one_new_approval(reopen, other):
    async def check():
        first, second = uuid4(), uuid4()
        original = frozenset((first, second))
        new_choice = uuid4()
        retry_input = uuid4()
        spec = replace(
            handlers().lookup("demo@1"),
            targets=lambda _, ref: frozenset([second]) if ref == new_choice else original,
            retry_input=lambda _, op, targets: retry_input if targets == (second,) else None,
        )
        async with database(reopen, Registry(spec)) as (a, b):
            scope, node = actor(), await activate(a)
            work, action = await approved(a, scope, node)
            ticket = work.ticket
            await start_change(a, ticket)
            result = Done(
                result_id=uuid4(),
                effects=(
                    Effect(target=first, state="applied", proof=uuid4()),
                    Effect(target=second, state=other, proof=uuid4()),
                ),
            )
            assert await a.settle(ticket, result)
            assert await a.release(ticket)
            assert (await b.snapshot(scope, ticket.run_id)).outcome == "partial_failed"
            op, items = await effects(b, scope, ticket.run_id)
            assert op == action.operation_id and set(items) == set(result.effects)
            args = (scope, ticket.run_id, uuid4(), op)
            if other == "unknown":
                with pytest.raises(Rejected, match="RETRY_DENIED"):
                    await retry(b, *args)
                assert not await a.claim(node, 0, uuid4())
                return
            new, same = await asyncio.gather(retry(a, *args), retry(b, *args))
            assert new == same
            with pytest.raises(Rejected):
                await retry(a, scope, ticket.run_id, uuid4(), op)
            with pytest.raises(Rejected):
                await revise(b, scope, new.run_id, uuid4(), uuid4())
            think = await b.claim(node, 0, uuid4())
            _, fresh = await b.enter(think, uuid4())
            assert fresh.retry_targets == (second,) and fresh.input_id == retry_input
            assert (
                fresh.origin == ticket.run_id
                and fresh.operation_id is None
                and fresh.value_id is None
            )
            wait = Wait(
                reason="approval",
                checkpoint_id=uuid4(),
                choices=(new_choice,),
                expires_at=deadline(),
            )
            with pytest.raises(Rejected, match="RETRY_TARGETS"):
                spec.validate(
                    fresh,
                    Producer.DIRECT,
                    wait.model_copy(update={"choices": (work.value_id,)}),
                )
            assert await b.settle(think, wait)
            assert await b.release(think)
            assert not await b.claim(node, 0, uuid4())
            view = await a.snapshot(scope, new.run_id)
            blocked = Registry(
                replace(spec, authorize=lambda *args: args[-1] != result.effects[1].proof)
            )
            a.registry = blocked
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await a.decide(
                    scope,
                    new.run_id,
                    Decision(
                        command_id=uuid4(),
                        action="approve",
                        wait_id=view.wait_id,
                        value_id=new_choice,
                    ),
                )
            assert await b.snapshot(scope, new.run_id) == view
            a.registry = b.registry
            await a.decide(
                scope,
                new.run_id,
                Decision(
                    command_id=uuid4(), action="approve", wait_id=view.wait_id, value_id=new_choice
                ),
            )
            change = await a.claim(node, 0, uuid4())
            _, approved_work = await a.enter(change, uuid4())
            assert approved_work.operation_id != op
            assert approved_work.retry_targets == (second,)
            original = a.registry
            a.registry = blocked
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await start_change(a, change)
            a.registry = original
            assert (await start_change(b, change)).operation_id == approved_work.operation_id
            assert await effects(a, scope, ticket.run_id) == (op, items)
            # 새 Run 정리와 원 Run 정리 사이에도 재시도는 다시 열리지 않는다.
            await b.decide(scope, new.run_id, Decision(command_id=uuid4(), action="cancel"))
            assert await b.release(change)
            assert await b.prune(deadline()) == 1
            with pytest.raises(Rejected, match="RETRY_DENIED"):
                await retry(a, scope, ticket.run_id, uuid4(), op)

    asyncio.run(check())


@pytest.mark.parametrize("cause", ["permission", "argument", "grant_deadline"])
def test_changed_authority_after_start_does_not_release_or_reissue_claim(reopen, cause):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            work, action = await approved(a, scope, node)
            t = work.ticket
            await start_change(a, t)
            spec = a.registry.lookup("demo@1")
            if cause == "permission":
                a.registry = Registry(replace(spec, authorize=lambda *_: False))
            elif cause == "argument":
                a.registry = Registry(
                    replace(
                        spec,
                        action=lambda *_: action.model_copy(update={"expected_revision": "other"}),
                    )
                )
            else:
                async with b.transaction() as cur:
                    await cur.execute(
                        "UPDATE runtime.rt_wait SET allowed_until=clock_timestamp() WHERE started_by=%s",
                        (t.claim_id,),
                    )
                assert await a.renew(t)
            with pytest.raises(Rejected):
                await a.check(t)
            with pytest.raises(Rejected, match="CHANGE_UNAVAILABLE"):
                await start_change(b, t)
            assert await a.settle(t, Done(result_id=uuid4()))
            expected = "succeeded" if cause == "grant_deadline" else "unconfirmed"
            assert (await b.snapshot(scope, t.run_id)).outcome == expected
            assert await PersistentOperationStore(b.pool).lookup(action) == "in_progress"

    asyncio.run(check())


def test_duplicate_effect_proof_is_isolated_without_partial_rows(reopen):
    async def check():
        x, y, proof = uuid4(), uuid4(), uuid4()
        spec = replace(handlers().lookup("demo@1"), targets=lambda *_: frozenset((x, y)))
        async with database(reopen, Registry(spec)) as (a, b):
            scope, node = actor(), await activate(a)
            for left, right, expected in [
                (proof, proof, "unconfirmed"),
                (proof, uuid4(), "succeeded"),
                (uuid4(), proof, "unconfirmed"),
                (uuid4(), uuid4(), "succeeded"),
            ]:
                work, _ = await approved(a, scope, node)
                t = work.ticket
                await start_change(a, t)
                assert await a.settle(
                    t,
                    Done(
                        result_id=uuid4(),
                        effects=(
                            Effect(target=x, proof=left, state="applied"),
                            Effect(target=y, proof=right, state="applied"),
                        ),
                    ),
                )
                assert await a.release(t)
                assert (await b.snapshot(scope, t.run_id)).outcome == expected
                assert len((await effects(b, scope, t.run_id))[1]) == (
                    2 if expected == "succeeded" else 0
                )

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["none", "duplicate", "reply_lost", "check_lost"])
def test_tool_caller_records_the_original_result_once(reopen, monkeypatch, fault):
    async def check():
        saved = []
        attempts = []

        async def execute(work, access):
            if work.ticket.kind == "think":
                return Done(result_id=uuid4())
            attempts.append(work)
            await access.start_tool()
            result = ToolResult(operation_id=work.operation_id, outcome="unknown")
            saved.append((work, result))
            await access.record_tool_result(result)
            if fault == "duplicate":
                await access.record_tool_result(result)
            return Unconfirmed()

        async with database(reopen, handlers(execute)) as (a, b):
            scope, node = actor(), await activate(a)
            run_id = await prepare(a, node, scope, Tool.PHONE)
            if fault == "check_lost":
                original = a.check

                async def interrupt(ticket, **kwargs):
                    if ticket.kind == "change" and attempts:
                        raise psycopg.OperationalError("connection lost after first start")
                    await original(ticket, **kwargs)

                monkeypatch.setattr(a, "check", interrupt)
            if fault == "reply_lost":
                record = PersistentOperationStore.record_result

                async def lost(store, claim, result):
                    await record(store, claim, result)
                    raise ConnectionError("recorded")

                monkeypatch.setattr(PersistentOperationStore, "record_result", lost)
            async with running(a):
                async with asyncio.timeout(5):
                    while (await b.snapshot(scope, run_id)).state != "ended":
                        await asyncio.sleep(0.01)
                peer = await b.direct(scope, request())
                assert (await until(b, scope, peer, "ended")).outcome == "succeeded"
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE NOT released")
            assert len(attempts) == 1 and len(saved) == int(fault != "check_lost")
            work = attempts[0]
            result = saved[0][1] if saved else "in_progress"
            action = a.registry.lookup("demo@1").action(
                scope, work.task_id, work.operation_id, work.value_id
            )
            assert await PersistentOperationStore(b.pool).lookup(action) == result
            assert (await b.snapshot(scope, run_id)).outcome == "unconfirmed"

    asyncio.run(check())


@pytest.mark.parametrize("cause", ["revoked", "expired"])
def test_verify_denied_after_claim_preserves_unknown_effect(reopen, cause):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            work, _ = await approved(a, scope, node)
            await start_change(a, work.ticket)
            assert await a.settle(work.ticket, Unconfirmed())
            assert await a.release(work.ticket)
            verify = await b.claim(node, 1, uuid4())
            assert verify.kind == "verify"
            if cause == "revoked":
                b.registry = handlers(authorize=lambda *_: False)
            else:
                async with a.transaction() as cur:
                    await cur.execute(
                        "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                        (verify.run_id,),
                    )
            assert not await b.enter(verify, uuid4())
            assert await b.release(verify)
            assert (await a.snapshot(scope, verify.run_id)).outcome == "unconfirmed"
            assert not await a.claim(node, 0, uuid4())

    asyncio.run(check())


def test_revoked_question_does_not_consume_wait(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            wait, value, _ = await park(a, run.run_id)
            a.registry = handlers(authorize=lambda *args: args[-1] != value)
            answer = Decision(command_id=uuid4(), action="answer", wait_id=wait, value_id=value)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await a.decide(scope, run.run_id, answer)
            assert not await b.status(scope, answer.command_id)
            assert (await b.snapshot(scope, run.run_id)).wait_id == wait
            assert not await b.claim(await activate(b), 0, uuid4())

    asyncio.run(check())


@pytest.mark.parametrize("approve_first", [True, False])
def test_cancel_and_approval_only_close_the_current_job(reopen, monkeypatch, approve_first):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            run, cmd = await approval(a, scope, node, request())
            stop = Decision(command_id=uuid4(), action="cancel")
            first, second = (cmd, stop) if approve_first else (stop, cmd)
            one_result, two_result = await overlap(
                monkeypatch,
                a,
                b,
                a.decide(scope, run.run_id, first),
                b.decide(scope, run.run_id, second),
            )
            assert not isinstance(one_result, Exception)
            assert isinstance(two_result, Rejected) is (not approve_first)
            assert (await b.snapshot(scope, run.run_id)).outcome == "cancelled"
            assert not await b.claim(node, 0, uuid4())
            async with b.transaction() as cur:
                assert not await one(
                    cur, "SELECT 1 FROM runtime.rt_wait WHERE started_by IS NOT NULL"
                )
            assert bool(await b.status(scope, cmd.command_id)) == approve_first

    asyncio.run(check())


@pytest.mark.parametrize("changed", ["revision", "targets", "unbound"])
def test_original_card_is_bound_before_the_decision(reopen, changed):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            original = a.registry.lookup("demo@1")
            target = uuid4()
            spec = replace(original, targets=lambda *_: frozenset({target}))
            a.registry = b.registry = Registry(spec)
            run = await a.direct(scope, request())
            choice = uuid4()
            ticket = await a.claim(node, 0, uuid4())
            assert await a.enter(ticket, uuid4())

            wait = Wait(
                reason="approval",
                choices=(choice,),
                checkpoint_id=uuid4(),
                expires_at=deadline() + timedelta(hours=1),
            )
            assert await a.settle(ticket, wait)
            assert await a.release(ticket)
            before = await b.snapshot(scope, run.run_id)
            async with b.transaction() as cur:
                card = await one(
                    cur,
                    """SELECT operation_id,started_by,approved_at,next_job,
                        expires_at<=clock_timestamp()+interval '30 minutes' AS capped
                        FROM runtime.rt_wait WHERE wait_id=%s""",
                    (before.wait_id,),
                )
                assert card["capped"] and card["operation_id"]
                assert card["started_by"] is card["approved_at"] is card["next_job"] is None
                if changed == "unbound":
                    await cur.execute("UPDATE runtime.rt_wait SET approved_targets=NULL")
            if changed == "revision":
                b.registry = Registry(
                    replace(
                        spec,
                        action=lambda *args: original.action(*args).model_copy(
                            update={"expected_revision": "new"}
                        ),
                    )
                )
            elif changed == "targets":
                b.registry = Registry(replace(spec, targets=lambda *_: frozenset({uuid4()})))
            command = Decision(
                command_id=uuid4(), action="approve", wait_id=before.wait_id, value_id=choice
            )
            with pytest.raises(Rejected, match="ACTION_CHANGED"):
                await b.decide(scope, run.run_id, command)
            assert await a.snapshot(scope, run.run_id) == before
            assert not await a.claim(node, 0, uuid4())
            assert await a.status(scope, command.command_id) is None

    asyncio.run(check())
