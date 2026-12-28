"""응답이 없는 변경은 원본 근거로만 확정한다. 복구는 쓰지 않는다."""

import asyncio

import pytest

from app.runtime.executor import execute_change
from app.runtime.recovery import recover_change
from mocks.memory import FakeOperationStore
from tests.integration.test_google_calendar import change
from tests.memory.lab.calendar_origin import CalendarOrigin, interrupt_update
from tests.memory.lab.test_idempotency import postgres


@pytest.mark.parametrize("loss", ["before", "after"])
def test_lost_reply_rechecks_the_source_once_before_answering(loss):
    async def scenario():
        action, store = change(), FakeOperationStore()
        source = CalendarOrigin(action, lose=loss)
        result = await execute_change(action, store, source.connector())
        applied = loss == "after"
        effects = ["apply"] if applied else []
        assert source.history == ["read", "attempt", *effects, "lost", "read"]
        assert result.outcome == ("succeeded" if applied else "unknown")
        assert result.data == ({"target_matches": True} if applied else {})
        check = await store.lookup(action)
        assert check.verdict == ("applied" if applied else "not_applied")
        assert check.evidence["marked"] is applied
        assert (await recover_change(action, store, source.connector())) == result
        assert source.history.count("read") == (2 if applied else 3)
        assert source.history.count("attempt") == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("edit", ["unchanged", "other", "unmarked", "start", "end", "offline"])
def test_only_our_marker_and_both_boundaries_resolve_an_unknown_change(edit):
    async def scenario():
        action, store = change(), FakeOperationStore()
        loss = "before" if edit in ("other", "unmarked") else "after"
        source = CalendarOrigin(action, lose=loss)

        def lose_read(method, *args):
            result = source.handle(method, *args)
            if method == "PUT":
                source.offline = True
            return result

        first = await execute_change(action, store, source.connector(transport=lose_read))
        assert first.outcome == "unknown" and source.history[-2:] == ["lost", "unavailable"]
        source.offline = edit == "offline"
        target = action.arguments["changes"]
        if edit == "unmarked":
            source.edit(**target)
        elif edit == "other":
            other = change()
            assert (await source.connector().update(other)).outcome == "succeeded"
            assert source.log[-1].marker == str(other.operation_id)
        elif edit in ("start", "end"):
            source.edit(**(target | {edit: "2030-04-09T17:30:00+09:00"}))
            assert source.log[-1].marker == str(action.operation_id)

        before = len(source.log)
        for invoke in (recover_change, execute_change):
            result = await invoke(action, store, source.connector())
            saved = await store.lookup(action)
            if edit == "unchanged":
                assert saved.verdict == "applied"
                assert result.outcome == "succeeded" and result.data == {"target_matches": True}
            else:
                # 미반영을 확인한 경우도 실행 결과는 unknown이므로 저장된 근거를 따로 본다.
                assert saved.verdict == "unknown"
                assert result.outcome == "unknown" and not result.data
        read = "unavailable" if source.offline else "read"
        assert source.history[before:] == [read] * (1 if edit == "unchanged" else 2)

    asyncio.run(scenario())


async def _persist_and_send(calendar, action):
    async with postgres() as store:
        await execute_change(action, store, calendar)


@pytest.mark.memory_db
@pytest.mark.parametrize("loss", ["before", "after"])
def test_worker_death_preserves_claim_and_allows_only_verification(loss):
    action = change()
    source = CalendarOrigin(action, lose=loss)
    interrupt_update(source, action, _persist_and_send)
    assert source.history[-1] == "lost"
    before = len(source.log)

    async def restart():
        async with postgres() as store:
            assert await store.lookup(action) == "in_progress"
            duplicate = await execute_change(action, store, source.connector())
            assert duplicate.outcome == "unknown" and len(source.log) == before
            result = await recover_change(action, store, source.connector())
            assert source.history[before:] == ["read"]
            assert result.outcome == ("succeeded" if loss == "after" else "unknown")
        async with postgres() as reopened:
            assert await execute_change(action, reopened, source.connector()) == result
        assert source.history[before:] == ["read"] * (1 if loss == "after" else 2)
        assert source.history.count("attempt") == 1
        assert source.history.count("apply") == int(loss == "after")

    asyncio.run(restart())
