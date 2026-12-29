"""실행 결과와 원본 근거의 저장 순서를 대역과 PostgreSQL에서 동일하게 검사한다."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app.contracts import Action, Scope, ToolResult, Verification
from app.contracts.interfaces import ActionConflict, ExecutionClaim
from app.memory.idempotency import PersistentOperationStore
from app.runtime import checkpoint
from mocks.memory import FakeOperationStore
from tools.memory_lab import db

NOW = datetime(2030, 4, 8, tzinfo=UTC)


@pytest.fixture
def action():
    return Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4()),
        tool_name="update_calendar_event",
        arguments={"event_id": "e1", "changes": {"value": 1}},
        expected_revision="r1",
    )


@asynccontextmanager
async def postgres():
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        async with AsyncConnectionPool(
            url,
            min_size=2,
            max_size=8,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row},
        ) as pool:
            store = PersistentOperationStore(pool)
            await store.setup()
            yield store


@pytest.fixture(params=["fake", pytest.param("postgres", marks=pytest.mark.memory_db)])
def exercise(request):
    async def run(scenario):
        if request.param == "fake":
            await scenario(FakeOperationStore())
        else:
            async with postgres() as store:
                await scenario(store)

    return lambda scenario: asyncio.run(run(scenario))


def observation(action, seconds, verdict="unknown"):
    return Verification(
        operation_id=action.operation_id,
        checked_at=NOW + timedelta(seconds=seconds),
        verdict=verdict,
        evidence={"revision": seconds},
    )


@pytest.mark.parametrize("verdict", ["unknown", "not_applied"])
@pytest.mark.parametrize("outcome", ["unknown", "failed", "succeeded"])
def test_observation_leaves_one_submission_for_owner(exercise, action, verdict, outcome):
    async def scenario(store):
        claim = await store.try_claim(action)
        check = observation(action, 1, verdict)
        await store.record_verification(action, check)
        result = ToolResult(operation_id=action.operation_id, outcome=outcome)
        other = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        with pytest.raises(ActionConflict):
            await store.record_result(other, result)
        await store.record_result(claim, result)
        if outcome == "unknown":
            assert await store.lookup(action) == check
            expected = observation(action, 2)
            await store.record_verification(action, expected)
        else:
            expected = result
            with pytest.raises(ActionConflict):
                await store.record_verification(action, observation(action, 2, "applied"))
        with pytest.raises(ActionConflict):
            await store.record_result(claim, result)
        assert await store.try_claim(action) == expected

    exercise(scenario)


def test_observation_order_and_final_proof(exercise, action):
    async def scenario(store):
        claim = await store.try_claim(action)
        check = observation(action, 1)
        await store.record_verification(action, check)
        await store.record_verification(action, check)
        for conflict in (
            observation(action, 0, "applied"),
            observation(action, 1, "applied"),
            check.model_copy(update={"evidence": {"revision": True}}),
        ):
            with pytest.raises(ActionConflict):
                await store.record_verification(action, conflict)
            assert await store.lookup(action) == check
        final = observation(action, 2, "applied")
        await store.record_verification(action, final)
        with pytest.raises(ActionConflict):
            await store.record_result(
                claim, ToolResult(operation_id=action.operation_id, outcome="unknown")
            )
        with pytest.raises(ActionConflict):
            await store.record_verification(action, observation(action, 3))
        assert await store.lookup(action) == final

    exercise(scenario)


def test_same_id_different_action_never_exposes_state(exercise, action):
    async def scenario(store):
        assert await store.lookup(action) is None
        with pytest.raises(ActionConflict):
            await store.record_verification(action, observation(action, 1))
        claim = await store.try_claim(action)
        for update in (
            {"scope": action.scope.model_copy(update={"account_id": uuid4()})},
            {"arguments": {"event_id": "e1", "changes": {"value": True}}},
            {"expected_revision": "r2"},
            {"task_id": uuid4()},
            {"tool_name": "change_setting"},
        ):
            other = action.model_copy(update=update)
            with pytest.raises(ActionConflict):
                await store.lookup(other)
            with pytest.raises(ActionConflict):
                await store.try_claim(other)
            with pytest.raises(ActionConflict):
                await store.record_verification(other, observation(other, 1))
        with pytest.raises(ActionConflict):
            await store.record_result(claim, ToolResult(operation_id=uuid4(), outcome="failed"))
        wrong = observation(action, 1).model_copy(update={"operation_id": uuid4()})
        with pytest.raises(ActionConflict):
            await store.record_verification(action, wrong)
        restored = Action.model_validate_json(action.model_dump_json())
        assert await store.lookup(restored) == "in_progress"

    exercise(scenario)


@pytest.mark.memory_db
def test_verifier_waits_for_in_flight_first_claim(action):
    async def scenario():
        async with postgres() as store, store.pool.connection() as owner:
            # 첫 선점의 커밋만 미뤄 다른 연결에서 아직 행을 볼 수 없게 한다.
            class HeldConnection:
                @asynccontextmanager
                async def connection(self):
                    yield owner

            check = observation(action, 1)
            async with asyncio.timeout(5), asyncio.TaskGroup() as group:
                async with owner.transaction():
                    claim = await PersistentOperationStore(HeldConnection()).try_claim(action)
                    write = group.create_task(store.record_verification(action, check))
                    while not write.done():
                        cur = await owner.execute(
                            """SELECT EXISTS (
                                   SELECT FROM pg_locks
                                   WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                               ) AS waiting"""
                        )
                        if (await cur.fetchone())["waiting"]:
                            break
                    assert not write.done()
            assert isinstance(claim, ExecutionClaim)
            assert await store.try_claim(action) == check

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_concurrent_claim_result_and_verification_survive_reopen(action):
    async def scenario():
        async with postgres() as store:
            start = asyncio.Barrier(8)

            async def client(second):
                await start.wait()
                owner = await store.try_claim(action)
                check = observation(action, second)
                try:
                    await store.record_verification(action, check)
                except ActionConflict:
                    # 더 최근에 확인된 근거가 먼저 저장된 경우만 거부할 수 있다.
                    assert (await store.lookup(action)).checked_at > check.checked_at
                return owner

            async with asyncio.timeout(10):
                results = await asyncio.gather(*(client(i) for i in range(8)))
            (owner,) = [r for r in results if isinstance(r, ExecutionClaim)]
            assert await store.lookup(action) == observation(action, 7)
            result = ToolResult(operation_id=action.operation_id, outcome="unknown")
            latest = observation(action, 8, "not_applied")
            first, second, verification = await asyncio.gather(
                store.record_result(owner, result),
                store.record_result(owner, result),
                store.record_verification(action, latest),
                return_exceptions=True,
            )
            assert verification is None
            assert [first, second].count(None) == 1
            assert isinstance(first or second, ActionConflict)
        async with postgres() as reopened:
            assert await reopened.try_claim(action) == latest
            with pytest.raises(ActionConflict):
                await reopened.record_result(owner, result)
            final = observation(action, 9, "applied")
            await reopened.record_verification(action, final)
        async with postgres() as restored:
            with pytest.raises(ActionConflict):
                await restored.record_verification(action, observation(action, 10))
            assert await restored.try_claim(action) == final

    asyncio.run(scenario())


async def age(store, *actions):
    async with store.pool.connection() as conn:
        await conn.execute(
            """UPDATE runtime.operation_store
               SET created_at=now()-interval '3 hours', updated_at=now()-interval '2 hours'
               WHERE operation_id=ANY(%s)""",
            ([action.operation_id for action in actions],),
        )


@pytest.mark.memory_db
def test_sweep_preserves_pending_submission_and_uses_last_write(action, monkeypatch):
    monkeypatch.setenv("RUNTIME_DATABASE_URL", os.environ[db.TEST_URL])

    async def scenario():
        async with postgres() as store, checkpoint.open_storage() as storage:
            pending = action.model_copy(update={"operation_id": uuid4()})
            abandoned = action.model_copy(update={"operation_id": uuid4()})
            claim = await store.try_claim(action)
            late = await store.try_claim(pending)
            await store.try_claim(abandoned)
            check = observation(pending, 1, "not_applied")
            await store.record_verification(pending, check)
            await age(store, action, pending, abandoned)
            await storage.store.sweep_ttl()
            assert await store.lookup(abandoned) is None
            assert await store.try_claim(action) == "in_progress"
            assert await store.try_claim(pending) == check

            await store.record_result(
                claim, ToolResult(operation_id=action.operation_id, outcome="unknown")
            )
            result = ToolResult(operation_id=pending.operation_id, outcome="failed")
            await store.record_result(late, result)
            proof = Verification(
                operation_id=action.operation_id, verdict="applied", checked_at=NOW
            )
            await store.record_verification(action, proof)
            await storage.store.sweep_ttl()
            assert await store.try_claim(action) == proof
            assert await store.try_claim(pending) == result
            async with store.pool.connection() as conn:
                row = await conn.execute(
                    "SELECT payload FROM runtime.operation_store WHERE operation_id=%s",
                    (action.operation_id,),
                )
                payload = (await row.fetchone())["payload"]
                assert set(payload) == {"operation_id", "verdict", "checked_at"}

            await age(store, action, pending)
            assert await store.try_claim(pending) == result
            async with store.pool.connection() as conn, conn.transaction():
                # 검증자가 작업 잠금을 잡고 최초 읽기를 하기 직전에도 수거하지 않는다.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"operation:{action.operation_id}",),
                )
                await storage.store.sweep_ttl()
                assert await store.lookup(action) == proof
                assert await store.lookup(pending) is None
            await storage.store.sweep_ttl()
            assert await store.lookup(action) is None

    asyncio.run(scenario())


@pytest.mark.memory_db
@pytest.mark.parametrize("closed", [False, True])
def test_sweep_waits_for_open_run_or_recovery_to_disappear(action, closed, monkeypatch):
    monkeypatch.setenv("RUNTIME_DATABASE_URL", os.environ[db.TEST_URL])

    async def scenario():
        async with postgres() as store, checkpoint.open_storage() as storage:
            run = str(uuid4())
            saved = ToolResult(operation_id=action.operation_id, outcome="unknown")
            await store.record_result(await store.try_claim(action), saved)
            other = action.model_copy(update={"operation_id": uuid4()})
            await store.record_result(
                await store.try_claim(other),
                ToolResult(operation_id=other.operation_id, outcome="failed"),
            )
            ref = {"operation_id": str(action.operation_id)}
            value = (
                {"closed_check": {"recheck": ref}}
                if closed
                else {"check": {"execution": {"calendar": {"action": ref}}}}
            )
            await storage.store.aput(checkpoint.RUNS, run, value)
            await age(store, action, other)
            await storage.store.sweep_ttl()
            assert await store.try_claim(action) == saved
            assert await store.lookup(other) is None

            async with store.pool.connection() as conn:
                await conn.execute(
                    "UPDATE runtime.store SET expires_at=now() WHERE prefix='runs' AND key=%s",
                    (run,),
                )
                async with conn.transaction():
                    await conn.execute(
                        "SELECT FROM runtime.store WHERE prefix='runs' AND key=%s FOR UPDATE",
                        (run,),
                    )
                    await storage.store.sweep_ttl()
                    assert await store.try_claim(action) == saved
            await storage.store.sweep_ttl()
            assert await store.lookup(action) is None

    asyncio.run(scenario())


@pytest.mark.memory_db
def test_booking_recovery_reuses_proof_without_resending():
    from tests.runtime.test_check_calendar import CalendarCase

    case = CalendarCase()
    case.resources.lose_response = True

    async def scenario():
        async with postgres() as store:
            case.store = store
            assert (await case.invoke()).outcome == "succeeded"
            proof = await store.lookup(case.action)
            assert proof.verdict == "applied"
        async with postgres() as reopened:
            case.store = reopened
            assert (await case.invoke(recover=True)).data == {"target_matches": True}
            assert await reopened.lookup(case.action) == proof
            assert case.resources.update_calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        PoolTimeout,
        errors.ReadOnlySqlTransaction,
        errors.UndefinedTable,
        errors.InsufficientPrivilege,
    ],
)
def test_database_failure_is_an_ordinary_transport_error(action, error, caplog):
    """실행부는 전송 오류만 미확인으로 처리한다. DB 드라이버의 오류를 그대로 넘기면 실행이 멈춘다."""

    class Broken:
        @asynccontextmanager
        async def connection(self):
            raise error("postgresql://비공개 주소")
            yield

    async def scenario():
        store = PersistentOperationStore(Broken())
        claim = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        result = ToolResult(operation_id=action.operation_id, outcome="unknown")
        for attempt in (
            store.try_claim(action),
            store.lookup(action),
            store.lookup_choice(action),
            store.record_result(claim, result),
            store.record_verification(action, observation(action, 1)),
        ):
            with pytest.raises(ConnectionError) as failed:
                await attempt
            assert "postgresql" not in str(failed.value) and failed.value.__cause__ is None

    asyncio.run(scenario())
    # 운영자는 종류로 원인을 가리고, 주소가 들 수 있는 원문은 남지 않는다.
    assert caplog.text.count(error.__name__) == 5 and "postgresql" not in caplog.text


def test_conflict_is_not_mistaken_for_a_database_failure(action):
    class Empty:
        rowcount = 0

        async def execute(self, *args):
            return self

        @asynccontextmanager
        async def connection(self):
            yield self

    claim = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
    result = ToolResult(operation_id=action.operation_id, outcome="unknown")
    with pytest.raises(ActionConflict):
        asyncio.run(PersistentOperationStore(Empty()).record_result(claim, result))
