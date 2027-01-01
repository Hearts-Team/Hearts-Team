"""종료가 입증된 기동의 만료 티켓만 회수한다. 전화는 발신 대역으로 확인한다."""

import asyncio
from dataclasses import replace
from functools import partial
from uuid import uuid4

import pytest

from app.runtime.queue.commands import Access, Decision, Done, Registry, Rejected, Tool, Wait
from app.runtime.queue.jobs import ticket_of
from app.runtime.queue.resources import close_tool, start_tool, tool_status
from app.runtime.queue.store import Commands, one

from .helpers import database, handlers
from .test_pool import running, until
from .test_process import start_other_process
from .test_resources import activate, actor, deadline, prepare
from .test_store import cancel, interrupt_write, request

pytestmark = pytest.mark.runtime_db


async def expire(queue, ticket):
    async with queue.transaction() as cur:
        await cur.execute(
            "UPDATE runtime.rt_ticket SET lease_until=clock_timestamp() WHERE claim_id=%s",
            (ticket.claim_id,),
        )
        assert cur.rowcount == 1


async def recover_one(queue, ticket):
    assert await queue.confirm_exit(ticket.instance_id, uuid4())
    await expire(queue, ticket)
    assert await queue.recover() == 1
    assert await queue.released(ticket)
    assert await queue.recover() == 0


def test_process_exit_and_expiry_must_both_match_before_one_reassignment(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            for _ in range(2):
                await a.direct(scope, request())
            # 독립 프로세스가 두 건을 선점하고 인계 전에 종료한다.
            await start_other_process()
            async with a.transaction() as cur:
                await cur.execute("SELECT * FROM runtime.rt_ticket ORDER BY dispatch")
                old, second = map(ticket_of, await cur.fetchall())
            dead = old.instance_id
            assert dead == second.instance_id
            live = await activate(b)
            await b.direct(actor(), request())
            peer = await b.claim(live, old.worker_id, uuid4())
            assert await b.enter(peer, uuid4())
            await expire(a, old)
            proof = uuid4()
            with monkeypatch.context() as patch:
                interrupt_write(patch, b, committed=False)
                with pytest.raises(Rejected, match="EXIT_UNCONFIRMED"):
                    await b.confirm_exit(dead, proof)
            assert await a.recover() == 0
            assert not await a.released(old)

            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=True)
                with pytest.raises(Rejected, match="EXIT_UNCONFIRMED"):
                    await a.confirm_exit(dead, proof)
            assert not await b.confirm_exit(dead, proof)
            with pytest.raises(Rejected, match="EXIT_CONFLICT"):
                await b.confirm_exit(live, proof)
            with pytest.raises(Rejected, match="EXIT_CONFLICT"):
                await b.confirm_exit(dead, uuid4())
            # 만료 전에도 종료된 기동의 선점·진입·철회를 허용하지 않는다.
            assert not await a.enter(second, uuid4())
            assert not await a.revoke(second)
            # Playground의 개별 회수는 다른 처리기의 만료 티켓과 실행권을 건드리지 않는다.
            assert await a.recover(handler="playground.turn@1") == 0
            assert not await a.released(old)
            assert sorted(await asyncio.gather(a.recover(), b.recover())) == [0, 1]
            assert await a.released(old)
            assert not await b.released(second)
            assert not await a.claim(dead, 2, uuid4())
            new = await b.claim(live, 1, uuid4())
            assert new.run_id == old.run_id and new.job_id == old.job_id
            assert new.generation == old.generation + 1
            assert await b.enter(new, uuid4())
            assert await a.interrupted((old, peer, new)) == {old.claim_id}
            assert not await a.settle(old, Done(result_id=uuid4()))
            assert not await a.release(old)
            assert not await b.released(new)
            await expire(b, second)
            await a.sweep()
            assert await b.released(second)
            assert (await b.snapshot(scope, second.run_id)).state == "ready"
            assert [e["event"] for e in await a.events(scope, new.run_id)] == [
                "accepted",
                "assigned",
                "recovered",
                "assigned",
            ]
            for ticket in (peer, new):
                assert await b.renew(ticket)
                assert await b.settle(ticket, Done(result_id=uuid4()))
                assert await b.release(ticket)

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["think_entered", "change_claimed", "change_entered"])
def test_interrupted_thinking_or_approved_change_does_not_run_again(reopen, stage):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            if stage == "think_entered":
                run = (await a.direct(scope, request())).run_id
            else:
                run = await prepare(a, node, scope, Tool.PHONE)
            ticket = await a.claim(node, 0, uuid4())
            if stage != "change_claimed":
                assert await a.enter(ticket, uuid4())
            await recover_one(b, ticket)
            result = await b.snapshot(scope, run)
            assert result.state == "ended"
            assert result.outcome == ("interrupted" if stage == "think_entered" else "not_started")
            assert not await b.claim(await activate(b), 0, uuid4())
            if stage != "think_entered":
                slot = await tool_status(b, scope, ticket)
                assert not slot["started"] and slot["closed_at"]
                with pytest.raises(Rejected, match="STALE_TICKET"):
                    await start_tool(a, ticket)
                events = [item["event"] for item in await a.events(scope, run)]
                assert events.count("approval") == events.count("approve") == 1
                assert "verification_pending" not in events

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["confirmed", "unsupported", "interrupted"])
def test_started_phone_is_only_verified_and_stays_occupied_until_closed(reopen, mode):
    async def check():
        sent, checked = [], []
        result = Done(result_id=uuid4())

        async def execute(work, access):
            sent.append((work.operation_id, await access.start_tool()))
            return result

        async def verify(work):
            assert work.ticket.kind == "verify" and work.tool is None
            checked.append(work.operation_id)
            return result

        spec = handlers(execute).lookup("demo@1")
        if mode != "unsupported":
            spec = replace(spec, verify=verify)
        async with database(reopen, Registry(spec)) as (a, b):
            scope, node = actor(), await activate(a)
            run = await prepare(a, node, scope, Tool.PHONE)
            ticket = await a.claim(node, 0, uuid4())
            _, work = await a.enter(ticket, uuid4())
            # 동일 작업의 발신만 기록하고 그 직후 응답 저장 없이 기동을 잃는다.
            await spec.execute(
                work,
                Access(check=partial(a.check, ticket), start_tool=partial(start_tool, a, ticket)),
            )
            call = sent[0][1]
            await recover_one(b, ticket)
            assert not await a.renew(ticket)
            assert not await a.settle(ticket, result)
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await start_tool(a, ticket)
            if mode == "interrupted":
                follow = await b.claim(await activate(b), 0, uuid4())
                assert follow.kind == "verify"
                _, inquiry = await b.enter(follow, uuid4())
                assert inquiry.operation_id == work.operation_id
                with pytest.raises(Rejected, match="TOOL_DENIED"):
                    await start_tool(b, follow)
                await recover_one(a, follow)
                assert not await a.claim(await activate(a), 0, uuid4())
            else:
                async with running(b):
                    await until(a, scope, ticket, "ended")
            view = await a.snapshot(scope, run)
            assert view.outcome == ("succeeded" if mode == "confirmed" else "unconfirmed")
            assert view.result_id == (result.result_id if mode == "confirmed" else None)
            assert checked == ([work.operation_id] if mode == "confirmed" else [])
            assert sent == [(work.operation_id, call)]
            slot = await tool_status(b, scope, ticket)
            assert slot["started"] and not slot["closed_at"]
            assert not await close_tool(b, actor(), Tool.PHONE, call, uuid4())
            proof = uuid4()
            assert await close_tool(b, scope, Tool.PHONE, call, proof)
            assert (await tool_status(a, scope, ticket))["proof_id"] == proof
            assert await a.snapshot(scope, run) == view

    asyncio.run(check())


@pytest.mark.parametrize("stage", ["waiting", "approved", "succeeded", "cancelled"])
def test_new_api_and_recovery_preserve_committed_state_after_missing_release(reopen, stage):
    async def check():
        async with database(reopen) as (a, b):
            scope, key, body = actor(), uuid4(), request()
            async with reopen() as original:
                api = Commands(original.store.conn, a.registry)
                submitted = await api.direct(scope, body, key)
            run = submitted.run_id
            old = await a.claim(await activate(a), 0, uuid4())
            assert await a.enter(old, uuid4())
            checkpoint, choice = uuid4(), uuid4()
            if stage == "succeeded":
                assert await a.settle(old, Done(result_id=uuid4()))
            elif stage == "cancelled":
                await b.decide(scope, run, cancel())
            else:
                assert await a.settle(
                    old,
                    Wait(
                        reason="approval",
                        checkpoint_id=checkpoint,
                        choices=(choice,),
                        expires_at=deadline(),
                    ),
                )
            # 새 API 연결만으로는 Worker를 시작하거나 미반납 티켓을 회수하지 않는다.
            async with reopen() as replacement:
                api = Commands(replacement.store.conn, a.registry)
                assert await api.direct(scope, body, key) == submitted
                observed = await api.snapshot(scope, run)
                if stage == "approved":
                    decision = Decision(
                        command_id=uuid4(),
                        action="approve",
                        wait_id=observed.wait_id,
                        value_id=choice,
                    )
                    receipt = await api.decide(scope, run, decision)
                else:
                    assert (observed.outcome or observed.state) == stage
                before = await api.snapshot(scope, run)
                history = await api.events(scope, run)

            live = await activate(b)
            assert not await b.claim(live, 0, uuid4())
            assert not await b.released(old)
            await recover_one(b, old)
            assert await a.snapshot(scope, run) == before
            assert await a.events(scope, run) == history
            assert not await a.release(old)
            if stage != "approved":
                assert not await b.claim(live, 0, uuid4())
                return
            assert await b.decide(scope, run, decision) == receipt
            async with b.transaction() as cur:
                approval = await one(
                    cur,
                    """
                    SELECT next_job,operation_id,started_by FROM runtime.rt_wait
                    WHERE wait_id=%s AND consumed='approve'
                    """,
                    (decision.wait_id,),
                )
            follow = await b.claim(live, 0, uuid4())
            assert follow.kind == "change" and follow.job_id == approval["next_job"]
            assert approval["started_by"] is None
            _, work = await b.enter(follow, uuid4())
            assert work.checkpoint_id == checkpoint and work.value_id == choice
            assert work.operation_id == approval["operation_id"]
            assert not await b.claim(live, 1, uuid4())

    asyncio.run(check())
