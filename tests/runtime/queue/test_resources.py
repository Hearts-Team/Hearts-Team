"""실제 발신 없이 두 API에서 같은 도구의 선점·사용·종료를 경합시킨다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.contracts import Scope
from app.runtime.queue.commands import Decision, Done, Next, Rejected, Request, Tool, Wait
from app.runtime.queue.resources import close_tool, start_manual_phone, start_tool, tool_status
from app.runtime.queue.store import one

from .helpers import database, handlers
from .test_store import interrupt_write

pytestmark = pytest.mark.runtime_db


def actor():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


def deadline():
    return datetime.now(UTC) + timedelta(minutes=5)


async def activate(queue):
    instance = await queue.register()
    await queue.transition(instance, "active")
    return instance


async def prepare(queue, instance, scope, tool):
    """일반 판단을 마치고 도구가 붙은 다음 Job을 만든다. 전화는 실제 승인 경로를 거친다."""
    run = await queue.direct(scope, Request(name="demo", input_id=uuid4()))
    ticket = await queue.claim(instance, 0, uuid4())
    assert ticket.run_id == run.run_id
    assert await queue.enter(ticket, uuid4())
    if tool == Tool.PHONE:
        choice = uuid4()
        outcome = Wait(
            reason="approval",
            checkpoint_id=uuid4(),
            choices=(choice,),
            tool=tool,
            expires_at=deadline(),
        )
    else:
        outcome = Next(checkpoint_id=uuid4(), tool=tool, start_before=deadline())
    assert await queue.settle(ticket, outcome)
    assert await queue.release(ticket)
    if tool == Tool.PHONE:
        wait = await queue.snapshot(scope, run.run_id)
        decision = Decision(
            command_id=uuid4(), action="approve", wait_id=wait.wait_id, value_id=choice
        )
        await queue.decide(scope, run.run_id, decision)
    return run.run_id


async def slot(queue, ticket):
    async with queue.transaction() as cur:
        return await one(
            cur, "SELECT * FROM runtime.rt_resource WHERE claim_id=%s", (ticket.claim_id,)
        )


def test_browser_rechecks_the_entered_generation_and_holds_until_matching_cleanup(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, other, node = actor(), actor(), await activate(a)
            run = await prepare(a, node, scope, Tool.BROWSER)
            old = await a.claim(node, 0, uuid4())
            with pytest.raises(Rejected, match="STALE_TICKET"):
                await start_tool(a, old)
            assert await b.revoke(old)
            assert (await slot(a, old))["closed_at"]
            ticket = await b.claim(node, 0, uuid4())
            assert ticket.generation > old.generation
            assert await b.enter(ticket, uuid4())
            for stale in (old, ticket.model_copy(update={"generation": old.generation})):
                with pytest.raises(Rejected, match="STALE_TICKET"):
                    await start_tool(a, stale)
            a.registry = handlers(authorize=lambda *_: False)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await start_tool(a, ticket)
            a.registry = b.registry
            results = await asyncio.gather(
                start_tool(a, ticket), start_tool(b, ticket), return_exceptions=True
            )
            assert sum(isinstance(result, UUID) for result in results) == 1
            call = (await slot(a, ticket))["call_id"]
            assert call in results
            assert any(isinstance(r, Rejected) and r.code == "TOOL_UNAVAILABLE" for r in results)
            await b.decide(scope, run, Decision(command_id=uuid4(), action="cancel"))
            assert await a.release(ticket)

            next_run = await prepare(a, node, other, Tool.BROWSER)
            assert await b.claim(node, 0, uuid4()) is None
            wrong_account = scope.model_copy(update={"account_id": uuid4()})
            proof = uuid4()
            assert not await close_tool(b, wrong_account, Tool.BROWSER, call, proof)
            assert not await close_tool(b, scope, Tool.SEARCH, call, proof)
            assert (await slot(b, ticket))["closed_at"] is None
            closed = await asyncio.gather(
                *(close_tool(q, scope, Tool.BROWSER, call, proof) for q in (a, b))
            )
            assert sorted(closed) == [False, True]
            new = await b.claim(node, 0, uuid4())
            assert new.run_id == next_run
            assert await b.enter(new, uuid4())
            second = await start_tool(b, new)
            assert not await close_tool(a, scope, Tool.BROWSER, call, uuid4())
            assert not await close_tool(a, other, Tool.BROWSER, second, proof)
            assert (await slot(a, new))["closed_at"] is None
            assert await close_tool(a, other, Tool.BROWSER, second, uuid4())

    asyncio.run(check())


@pytest.mark.parametrize("change", ["cancel", "lease", "deadline", "approval"])
def test_cancel_expiry_or_unmatched_approval_prevents_first_use(reopen, change):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            tool = Tool.PHONE if change == "approval" else Tool.SEARCH
            run = await prepare(a, node, scope, tool)
            ticket = await a.claim(node, 0, uuid4())
            assert await a.enter(ticket, uuid4())
            cancel = Decision(command_id=uuid4(), action="cancel")
            if change == "cancel":
                await b.decide(scope, run, cancel)
            else:
                async with b.transaction() as cur:
                    await cur.execute(
                        {
                            "deadline": "UPDATE runtime.rt_run SET start_before=clock_timestamp() WHERE run_id=%s",
                            "lease": "UPDATE runtime.rt_ticket SET lease_until=clock_timestamp() WHERE run_id=%s",
                            "approval": "UPDATE runtime.rt_wait SET next_job=NULL WHERE run_id=%s",
                        }[change],
                        (run,),
                    )
            with pytest.raises(Rejected):
                await start_tool(a, ticket)
            resource = await slot(a, ticket)
            assert not resource["started"]
            assert not await close_tool(b, scope, tool, resource["call_id"], uuid4())
            await b.decide(scope, run, cancel)
            assert await a.release(ticket)
            assert (await slot(a, ticket))["closed_at"]

    asyncio.run(check())


def test_manual_and_agent_calls_compete_for_one_remaining_slot(reopen):
    async def check():
        async with database(reopen) as (a, b):
            first, manual, agent = actor(), actor(), actor()
            node, key, due = await activate(a), uuid4(), deadline()
            with pytest.raises(Rejected, match="TOOL_EXPIRED"):
                await start_manual_phone(a, first, key, due - timedelta(minutes=10))
            held = await start_manual_phone(a, first, key, due)
            assert held == key
            same_user = first.model_copy(update={"assistant_id": uuid4(), "account_id": uuid4()})
            with pytest.raises(Rejected, match="PHONE_FULL"):
                await start_manual_phone(b, same_user, uuid4(), due)
            run = await prepare(b, node, agent, Tool.PHONE)
            operation = uuid4()
            ticket, result = await asyncio.gather(
                b.claim(node, 0, uuid4()),
                start_manual_phone(a, manual, operation, due),
                return_exceptions=True,
            )
            if ticket is None:
                assert result == operation
                assert await close_tool(b, manual, Tool.PHONE, result, uuid4())
                ticket = await b.claim(node, 0, uuid4())
            else:
                assert isinstance(result, Rejected) and result.code == "PHONE_FULL"
            assert ticket.run_id == run
            _, work = await b.enter(ticket, uuid4())
            call, duplicate = await asyncio.gather(
                start_tool(b, ticket),
                start_manual_phone(a, agent, work.operation_id, due),
                return_exceptions=True,
            )
            assert isinstance(call, UUID)
            assert isinstance(duplicate, Rejected) and duplicate.code == "OPERATION_USED"
            await b.decide(agent, run, Decision(command_id=uuid4(), action="cancel"))
            assert await b.release(ticket)
            with pytest.raises(Rejected, match="PHONE_FULL"):
                await start_manual_phone(a, actor(), uuid4(), due)
            assert await close_tool(a, agent, Tool.PHONE, call, uuid4())
            assert await close_tool(b, first, Tool.PHONE, held, uuid4())
            for scope, used in ((first, key), (agent, work.operation_id)):
                with pytest.raises(Rejected, match="OPERATION_USED"):
                    await start_manual_phone(a, scope, used, due)
            if isinstance(result, Rejected):
                assert await start_manual_phone(a, manual, operation, due) == operation

    asyncio.run(check())


def test_search_limit_is_two_per_user_and_four_total_even_after_worker_release(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)

            async def search(who):
                await prepare(a, node, who, Tool.SEARCH)
                ticket = await b.claim(node, 0, uuid4())
                assert await b.enter(ticket, uuid4())
                call = await start_tool(b, ticket)
                assert await b.settle(ticket, Done(result_id=uuid4()))
                assert await b.release(ticket)
                return call

            first = await search(scope)
            await search(scope.model_copy(update={"account_id": uuid4()}))
            await prepare(a, node, scope, Tool.SEARCH)
            assert await b.claim(node, 0, uuid4()) is None
            await search(actor())
            await search(actor())
            await prepare(a, node, actor(), Tool.SEARCH)
            assert await b.claim(node, 0, uuid4()) is None
            assert await close_tool(a, scope, Tool.SEARCH, first, uuid4())
            assert await b.claim(node, 0, uuid4())

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-response"])
def test_unknown_start_never_grants_a_second_use(reopen, monkeypatch, committed):
    async def check():
        async with database(reopen) as (a, b):
            scope, node = actor(), await activate(a)
            await prepare(a, node, scope, Tool.BROWSER)
            ticket = await a.claim(node, 0, uuid4())
            assert await a.enter(ticket, uuid4())
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="TOOL_UNCONFIRMED"):
                    await start_tool(a, ticket)
            assert await tool_status(b, actor(), ticket) is None
            assert await tool_status(b, scope, ticket.model_copy(update={"generation": 0})) is None
            state = await tool_status(b, scope, ticket)
            assert state["started"] is committed and state["closed_at"] is None
            if committed:
                with pytest.raises(Rejected, match="TOOL_UNAVAILABLE"):
                    await start_tool(b, ticket)
            else:
                assert await start_tool(b, ticket) == state["call_id"]
            proof = uuid4()
            with monkeypatch.context() as patch:
                interrupt_write(patch, b, committed=committed)
                with pytest.raises(Rejected, match="CLOSE_UNCONFIRMED"):
                    await close_tool(b, scope, Tool.BROWSER, state["call_id"], proof)
            assert (
                await close_tool(a, scope, Tool.BROWSER, state["call_id"], proof)
            ) is not committed
            assert (await tool_status(a, scope, ticket))["proof_id"] == proof

    asyncio.run(check())
