"""앱 접수 키의 발급·소비·불명과 현재 권한을 독립된 두 연결로 확인한다."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.runtime.queue.commands import Decision, Registry, Rejected
from app.runtime.queue.receipts import Intake, Status
from app.runtime.queue.store import one

from .helpers import database, handlers
from .test_store import actor, cancel, interrupt_write, park, request

pytestmark = pytest.mark.runtime_db
UNKNOWN = Status(state="unknown_outcome")


def deadline():
    return datetime.now(UTC) + timedelta(hours=3)


def test_issue_once_and_recover_without_body_across_connections(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, payload, evidence = (
                actor().model_copy(update={"account_id": None}),
                request(),
                uuid4(),
            )

            def authorize(owner, kind, ref, run_id, body):
                return (owner, kind, ref) == (scope, "request", evidence) and body in (
                    None,
                    payload,
                )

            left, right = Intake(a, authorize), Intake(b, authorize)
            key, same = await asyncio.gather(
                left.issue(scope, evidence, expires_at=deadline()),
                right.issue(scope, evidence, expires_at=deadline()),
            )
            assert key == same
            async with a.transaction() as cur:
                before = await one(cur, "SELECT * FROM runtime.rt_receipt")
                assert before["expires_at"] - before["issued_at"] == timedelta(hours=2)
                assert str(payload.input_id) not in str(before)
            assert await right.request_status(scope, key) == UNKNOWN
            assert await right.command_status(scope, key) == UNKNOWN
            with pytest.raises(Rejected, match="UNKNOWN_OUTCOME"):
                await a.direct(scope, payload, key)
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await right.submit(scope, key, request())
            first, replay = await asyncio.gather(
                left.submit(scope, key, payload), right.submit(scope, key, payload)
            )
            assert first == replay == await right.request_status(scope, key)
            assert first.model_dump() == {"state": "accepted", "run_id": first.run_id}
            assert await a.events(scope, first.run_id) == [{"seq": 1, "event": "accepted"}]
            for field in ("user_id", "assistant_id", "account_id"):
                other = scope.model_copy(update={field: uuid4()})
                assert await left.request_status(other, key) == UNKNOWN
                with pytest.raises(Rejected, match="UNKNOWN_OUTCOME"):
                    await right.submit(other, key, payload)
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await right.submit(scope, key, request())
            denied = Intake(b, lambda *_: False)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await denied.request_status(scope, key)
            b.registry = handlers(authorize=lambda *_: False)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await right.request_status(scope, key)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await right.submit(scope, key, payload)
            async with a.transaction() as cur:
                after = await one(cur, "SELECT * FROM runtime.rt_receipt")
                assert after["expires_at"] == before["expires_at"]
                assert after["state"] == "accepted"
                assert str(payload.input_id) not in str(after)

    asyncio.run(check())


def test_one_approval_and_one_final_rejection_for_consumed_wait(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            other = await a.direct(scope, request())
            wait, value, _ = await park(a, run.run_id, "approval")
            originals = {}

            def authorize(owner, kind, ref, target, payload):
                return target == run.run_id and (payload is None or payload == originals[ref])

            left, right = Intake(a, authorize), Intake(b, authorize)

            async def approval():
                evidence = uuid4()
                key = await left.issue(scope, evidence, run_id=run.run_id, expires_at=deadline())
                originals[evidence] = Decision(
                    command_id=key, action="approve", wait_id=wait, value_id=value
                )
                return originals[evidence]

            first, second = await approval(), await approval()
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await right.decide(scope, other.run_id, first)
            accepted = await left.decide(scope, run.run_id, first)
            assert accepted == await right.decide(scope, run.run_id, first)
            assert accepted == await right.command_status(scope, first.command_id)
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await right.decide(
                    scope, run.run_id, first.model_copy(update={"value_id": uuid4()})
                )
            for api in (left, right):
                with pytest.raises(Rejected, match="STALE_WAIT"):
                    await api.decide(scope, run.run_id, second)
                assert await api.command_status(scope, second.command_id) == Status(
                    state="rejected"
                )
            assert (await a.snapshot(scope, run.run_id)).revision == 3
            async with a.transaction() as cur:
                assert (await one(cur, "SELECT count(*) AS n FROM runtime.rt_client_command"))[
                    "n"
                ] == 1
            b.registry = handlers(authorize=lambda *args: args[-1] != value)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await right.command_status(scope, first.command_id)
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await right.decide(scope, run.run_id, first)

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True])
def test_lost_ack_does_not_consume_another_wait(reopen, monkeypatch, committed):
    async def check():
        async with database(reopen) as (a, b):
            scope, client, recovery = (
                actor(),
                Intake(a, lambda *_: True),
                Intake(b, lambda *_: True),
            )
            run = await a.direct(scope, request())
            wait, value, _ = await park(a, run.run_id)
            key = await client.issue(scope, uuid4(), run_id=run.run_id, expires_at=deadline())
            answer = Decision(command_id=key, action="answer", wait_id=wait, value_id=value)
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await client.decide(scope, run.run_id, answer)
                assert await client.command_status(scope, key) == UNKNOWN
            status = await recovery.command_status(scope, key)
            accepted = Status(state="accepted", run_id=run.run_id)
            assert status == (accepted if committed else UNKNOWN)
            assert (await b.snapshot(scope, run.run_id)).revision == 2 + int(committed)
            assert await recovery.decide(scope, run.run_id, answer) == accepted
            assert (await b.snapshot(scope, run.run_id)).revision == 3
            assert await recovery.command_status(scope, key) == accepted

    asyncio.run(check())


def test_deleted_expired_and_legacy_ids_cannot_start_again(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, client, payload = actor(), Intake(a, lambda *_: True), request()
            legacy = uuid4()
            await a.direct(scope, payload, legacy)
            assert await client.request_status(scope, legacy) == UNKNOWN
            with pytest.raises(Rejected, match="UNKNOWN_OUTCOME"):
                await client.submit(scope, legacy, payload)
            key = await client.issue(scope, uuid4(), expires_at=deadline())
            run = await client.submit(scope, key, payload)
            stop_id = await client.issue(scope, uuid4(), run_id=run.run_id, expires_at=deadline())
            stop = Decision(command_id=stop_id, action="cancel")
            await client.decide(scope, run.run_id, stop)
            assert await b.prune(deadline()) == 1
            # 먼저 지운 원본의 발급 이력만으로 접수 성공을 알리거나 새 Run을 만들 수 없다.
            assert await client.request_status(scope, key) == UNKNOWN
            assert await client.command_status(scope, stop_id) == UNKNOWN
            with pytest.raises(Rejected, match="UNKNOWN_OUTCOME"):
                await client.submit(scope, key, payload)
            pending = await client.issue(scope, uuid4(), expires_at=deadline())
            async with b.transaction() as cur:
                await cur.execute("UPDATE runtime.rt_receipt SET expires_at=clock_timestamp()")
            for _ in range(2):
                for stale in (key, pending, uuid4()):
                    assert await client.request_status(scope, stale) == UNKNOWN
                    with pytest.raises(Rejected, match="UNKNOWN_OUTCOME"):
                        await client.submit(scope, stale, payload)
                await b.prune(deadline())
            async with b.transaction() as cur:
                assert not await one(cur, "SELECT 1 FROM runtime.rt_receipt")
                assert (await one(cur, "SELECT count(*) AS n FROM runtime.rt_run"))["n"] == 1

    asyncio.run(check())


def test_edit_replay_rechecks_original_and_new_approval_authority(reopen):
    async def check():
        async with database(reopen) as (a, b):
            a.registry = Registry(
                replace(a.registry.lookup("demo@1"), authorize_edit=lambda *_: True)
            )
            scope, client = actor(), Intake(a, lambda *_: True)
            run = await a.direct(scope, request())
            wait, old, _ = await park(a, run.run_id, "approval")
            key = await client.issue(scope, uuid4(), run_id=run.run_id, expires_at=deadline())
            new = uuid4()
            edit = Decision(command_id=key, action="edit", wait_id=wait, value_id=new)
            accepted = await client.decide(scope, run.run_id, edit)
            assert await client.decide(scope, run.run_id, edit) == accepted
            assert (await a.snapshot(scope, run.run_id)).choices == (new,)
            for denied in (old, new):
                b.registry = Registry(
                    replace(a.registry.lookup("demo@1"), authorize=lambda *args: args[-1] != denied)
                )
                with pytest.raises(Rejected, match="FORBIDDEN"):
                    await Intake(b, lambda *_: True).command_status(scope, key)
            await a.decide(scope, run.run_id, cancel())

    asyncio.run(check())


def test_playground_status_reads_the_same_postgres_receipt_without_allocating_work(
    reopen, monkeypatch
):
    from app.playground import scope_for

    from ..api_helpers import local_client

    async def check():
        async with database(reopen) as (a, b):
            scope, original = scope_for("local", "local"), request()
            sender = Intake(a, lambda *_: True)
            reader = Intake(b, lambda owner, *_: owner == scope)
            key = await sender.issue(scope, uuid4(), expires_at=deadline())
            receipt = await sender.submit(scope, key, original)
            monkeypatch.setattr(client.app.state, "runtime_intake", reader, raising=False)
            for _ in range(2):
                response = await asyncio.to_thread(
                    client.post, "/runs/status", json={"request_id": str(key)}
                )
                assert response.status_code == 200 and response.json() == receipt.model_dump(
                    mode="json"
                )
            async with a.transaction() as cur:
                assert (await one(cur, "SELECT count(*) AS n FROM runtime.rt_run"))["n"] == 1
                assert not await one(cur, "SELECT FROM runtime.rt_ticket")
            assert await b.events(scope, receipt.run_id) == [{"seq": 1, "event": "accepted"}]

    with local_client() as client:
        client.portal.call(check)
