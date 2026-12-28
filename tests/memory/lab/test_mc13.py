"""한 승인을 여러 작업자가 전달해도 영속 실행권과 실제 적용은 한 번이다."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from app.contracts import ApprovalStatus
from app.contracts.interfaces import ActionConflict, ExecutionClaim
from app.runtime import checkpoint, graph, runs
from app.runtime.executor import execute_change
from mocks.memory import FakeOperationStore
from mocks.runtime import calendar_change_spec
from tests.integration.test_google_calendar import DENTAL, change
from tests.memory.lab.calendar_origin import CalendarOrigin
from tests.memory.lab.test_idempotency import postgres
from tests.runtime.run_helpers import call, script, tool_result, until, use


@pytest.mark.memory_db
@pytest.mark.parametrize("workers", [1, 2, 8])
def test_one_owner_one_transmission_and_one_effect_across_reopen(workers):
    async def scenario():
        action = change()
        source = CalendarOrigin(action)
        async with postgres() as store:
            start = asyncio.Barrier(workers)
            claims = []
            claim = store.try_claim

            async def contend(request):
                await start.wait()
                result = await claim(request)
                claims.append(result)
                return result

            store.try_claim = contend
            async with asyncio.timeout(10):
                results = await asyncio.gather(
                    *(execute_change(action, store, source.connector()) for _ in range(workers))
                )
            assert len(claims) == workers
            assert sum(isinstance(c, ExecutionClaim) for c in claims) == 1
            assert any(r.outcome == "succeeded" for r in results)
            assert all(r.outcome in {"succeeded", "unknown"} for r in results)
        async with postgres() as reopened:
            replay = await execute_change(action, reopened, source.connector())
            assert replay.outcome == "succeeded"
            different = change(
                operation_id=action.operation_id,
                task_id=action.task_id,
                arguments=action.arguments | {"event_id": "other"},
            )
            with pytest.raises(ActionConflict):
                await execute_change(different, reopened, source.connector())
        assert source.history == ["read", "attempt", "apply", "response"]
        assert source.log[-1].marker == str(action.operation_id)

    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["rejected", "expired"])
def test_refusal_cannot_acquire_a_calendar_grant(monkeypatch, decision):
    template = change()
    source, store = CalendarOrigin(template), FakeOperationStore()
    spec = calendar_change_spec(
        template.scope, {DENTAL["id"]: DENTAL["etag"]}, store, source.connector()
    )
    start = template.arguments["changes"]["start"]
    model = script([call(spec.tool.name, event_id=DENTAL["id"], changes={"start": start})], "중단")
    use(monkeypatch, model, spec)
    if decision == "expired":
        monkeypatch.setattr(graph, "APPROVAL_TTL", timedelta(milliseconds=50))

    async def scenario():
        run = runs.Run(
            "일정을 옮겨 줘", "mock", template.scope, storage=checkpoint.memory_storage()
        )
        if decision == "rejected":
            await until(lambda: run.waiting)
            assert run.decide(ApprovalStatus.REJECTED)
        # 첫 worker는 승인 대기에 들어갈 때도 종료한다. 만료 후 재개한 결과까지 기다린다.
        await until(lambda: run.result)
        await run.worker
        assert run.view().approval.status == decision
        assert tool_result(model)["data"] == {"approval": decision}
        assert not run.decide(ApprovalStatus.APPROVED)
        assert await store.lookup(run.approval.action) is None
        assert not source.log

    asyncio.run(scenario())


@pytest.mark.parametrize("when", ["claim", "result"])
def test_store_failure_never_licenses_a_second_write(when):
    async def scenario():
        action = change()
        source, store = CalendarOrigin(action), FakeOperationStore()
        field = "try_claim" if when == "claim" else "record_result"
        original = getattr(store, field)
        setattr(store, field, AsyncMock(side_effect=ConnectionError))
        with pytest.raises(ConnectionError):
            await execute_change(action, store, source.connector())
        setattr(store, field, original)
        if when == "claim":
            assert await store.lookup(action) is None
            assert not source.log
        else:
            assert await store.lookup(action) == "in_progress"
            assert (await execute_change(action, store, source.connector())).outcome == "unknown"
            assert source.history == ["read", "attempt", "apply", "response"]

    asyncio.run(scenario())
