"""본인용 활동 내역과 서버 진단 로그의 데이터 경계."""

import asyncio
import logging
from datetime import timedelta
from uuid import uuid4

import pytest

from app.contracts import ApprovalStatus, Scope, TaskSource, TaskStatus, ToolResultField
from app.core.logging import logger
from app.runtime import checkpoint, runs
from app.runtime.activity import ActivityHistory
from app.runtime.previews import RunPreviews

from .test_approval import Bank, call, script, start, use
from .test_approval import reopen as reopen


def scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


async def page(history, owner, limit=20, offset=0):
    return await history.page(owner, limit=limit, offset=offset)


async def add(history, owner):
    private = "synthetic-private"
    preview = RunPreviews(
        labels=[private],
        calls={1: ToolResultField(call_index=1, label=private, value=private, outcome="unknown")},
    )
    await history.record(
        owner, TaskSource.USER, TaskStatus.FAILED, preview, ApprovalStatus.APPROVED
    )


def test_scope_constraints_expiry_and_deletion_across_reopen(reopen, monkeypatch):
    minutes = 30 * 24 * 60
    monkeypatch.setenv("HEARTS_ACTIVITY_RETENTION_MINUTES", str(minutes))

    async def expiry(store, key):
        async with store.conn.connection() as conn:
            cursor = await conn.execute(
                "SELECT created_at, expires_at, ttl_minutes FROM runtime.store WHERE key = %s",
                (str(key),),
            )
            row = await cursor.fetchone()
            assert row["ttl_minutes"] == minutes
            assert row["expires_at"] - row["created_at"] == timedelta(days=30)
            return row["expires_at"]

    async def scenario():
        owner = scope()
        async with reopen() as storage:
            history = storage.activities
            await add(history, owner)
            (entry,) = (await page(history, owner)).items
            assert "synthetic-private" not in entry.model_dump_json()
            assert entry.actions[0].kind == "도구"
            assert entry.actions[0].outcome == "unknown"
            if history.store is not None:
                assert history.minutes == minutes
                expires = await expiry(history.store, entry.activity_id)
                namespace = (
                    "activities",
                    str(owner.user_id),
                    str(owner.assistant_id),
                    str(owner.account_id),
                )
                row = await history.store.aget(namespace, str(entry.activity_id))
                assert row.value == entry.model_dump(mode="json")
                # 테스트 DB의 만료 직후, 정리 작업을 기다리는 동안에도 노출하지 않는다.
                await history.store.aput(
                    namespace, str(uuid4()), row.value, ttl=0.0001, index=False
                )
                await asyncio.sleep(0.03)
        async with reopen() as storage:
            history = storage.activities
            assert (await page(history, owner)).items == [entry]
            if history.store is not None:
                assert await expiry(history.store, entry.activity_id) == expires
            for field in ("user_id", "assistant_id", "account_id"):
                wrong = owner.model_copy(update={field: uuid4()})
                assert not (await page(history, wrong)).items
                assert not await history.delete(wrong, entry.activity_id)
            missing = owner.model_copy(update={"account_id": None})
            assert not (await page(history, missing)).items
            assert not await history.delete(missing, entry.activity_id)
            assert await history.delete(owner, entry.activity_id)
        async with reopen() as storage:
            assert not (await page(storage.activities, owner)).items

    asyncio.run(scenario())


def test_volatile_history_is_bounded_per_scope():
    async def scenario():
        history = ActivityHistory()
        owner, other = scope(), scope()
        await add(history, owner)
        for _ in range(51):
            await add(history, other)
        assert len((await page(history, owner)).items) == 1
        first = await page(history, other, 49)
        last = await page(history, other, 49, 49)
        assert first.has_more and not last.has_more
        assert len(first.items) == 49 and len(last.items) == 1
        assert first.items[0].finished_at >= last.items[0].finished_at
        assert last.items[0] not in first.items
        assert not (await page(ActivityHistory(), owner)).items

    asyncio.run(scenario())


def test_storage_does_not_persist_activity_without_retention(reopen, monkeypatch):
    monkeypatch.delenv("HEARTS_ACTIVITY_RETENTION_MINUTES", raising=False)

    async def scenario():
        owner = scope()
        async with reopen() as storage:
            await add(storage.activities, owner)
            assert len((await page(storage.activities, owner)).items) == 1
            assert not await storage.store.asearch(("activities", str(owner.user_id)))

    asyncio.run(scenario())


def test_only_final_results_survive_approval_restore(reopen, monkeypatch):
    monkeypatch.setenv("HEARTS_ACTIVITY_RETENTION_MINUTES", "60")
    bank = Bank()
    use(
        monkeypatch,
        script([call(amount=12, memo="synthetic-private")], "synthetic-answer"),
        bank.spec(),
    )

    async def scenario():
        async with reopen() as storage:
            run = start(storage)
            await run.worker
            owner = run.task.scope
            assert run.waiting and not (await page(storage.activities, owner)).items
            await run.suspend()
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run.id]
            assert restored.decide(ApprovalStatus.APPROVED)
            await restored.worker
            await restored.cancel()
        async with reopen() as storage:
            (item,) = (await page(storage.activities, owner)).items
            assert item.last_approval == "approved"
            assert item.actions[0].outcome == "succeeded"
            assert len(bank.sent) == 1
            for value in ("synthetic-", str(run.id), str(run.task.task_id), str(owner.user_id)):
                assert value not in item.model_dump_json()
            assert await storage.activities.delete(owner, item.activity_id)
            assert run.id not in await runs.restore_runs(storage, None)
            assert not (await page(storage.activities, owner)).items

    asyncio.run(scenario())


def test_history_failure_never_retries_or_logs_content(monkeypatch, caplog):
    async def fail(*args):
        raise ValueError("synthetic-private")

    model = script("ok")
    use(monkeypatch, model)
    caplog.set_level(logging.INFO, logger=logger.name)

    async def scenario():
        storage = checkpoint.memory_storage()
        monkeypatch.setattr(storage.activities, "record", fail)
        run = start(storage)
        await run.worker
        assert run.result.status == "completed" and model.ainvoke.await_count == 1
        assert not await storage.store.asearch(runs.RUNS)

    asyncio.run(scenario())
    assert '"stage":"activity"' in caplog.text and "SAVE_FAILED" in caplog.text
    assert "synthetic-private" not in caplog.text


def test_persistence_requires_explicit_duration_and_database(monkeypatch):
    async def scenario():
        async with checkpoint.open_storage():
            pytest.fail("잘못된 설정으로 활동 기록을 저장하면 안 됩니다.")

    for value, url in [("30", ""), ("-1", "postgresql://invalid"), ("0", "postgresql://invalid")]:
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        monkeypatch.setenv("HEARTS_ACTIVITY_RETENTION_MINUTES", value)
        with pytest.raises(ValueError, match="활동 내역"):
            asyncio.run(scenario())
