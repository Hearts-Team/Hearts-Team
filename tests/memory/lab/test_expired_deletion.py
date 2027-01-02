"""기간이 끝난 기억은 사용자가 다시 대화하지 않아도 DB에서 지워진다. 실제 모델을 호출하지 않는다."""

import asyncio
import hashlib
import os
from datetime import UTC, datetime, timedelta
from functools import partialmethod
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.contracts import Memory
from app.memory.conversation import SEOUL
from app.memory.evidence import Evidence, MemoryInput, MemoryReduced
from app.memory.store import MemoryStore, delete_expired_memories, is_active
from app.runtime import checkpoint
from tests.memory.test_conversation import scope
from tools.memory_lab import db, panel, worker

pytestmark = pytest.mark.memory_db
PAST = datetime(2020, 1, 1, tzinfo=SEOUL)
EXPIRED = Memory(text="기간이 끝난 말", source="chat:1", expires_at=PAST)
VALID = Memory(text="아직 유효한 말", source="chat:2", expires_at=datetime(2999, 1, 1, tzinfo=UTC))
FOREVER = Memory(text="기간이 없는 말", source="chat:3")


@pytest.fixture(autouse=True)
def database(monkeypatch):
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        yield


async def texts(store, owner):
    return {m.text for m in (await MemoryStore(store, owner).load()).values()}


def memory_rows(store, owner):
    """SQL로 기억 행을 직접 다룰 때 쓰는 prefix와 연결 풀."""
    pool = getattr(store, "conn", None)
    assert isinstance(pool, AsyncConnectionPool)
    return ".".join(MemoryStore(store, owner).namespace), pool


def test_server_deletes_stored_expired_memories_without_a_conversation(monkeypatch):
    owner = scope()
    other = owner.model_copy(update={"account_id": uuid4()})

    async def scenario():
        async with checkpoint.open_storage() as storage:
            await MemoryStore(storage.store, owner).remember(uuid4(), [EXPIRED, VALID, FOREVER])
            await MemoryStore(storage.store, other).remember(uuid4(), [EXPIRED])
            # 기억이 아닌 기록은 내용에 만료 시각이 있어도 이 규칙으로 지우지 않는다.
            row = {"expires_at": PAST.isoformat()}
            await storage.store.aput(("memories_note",), str(owner.user_id), row, ttl=None)
            assert EXPIRED.text in await texts(storage.store, owner)

        # 이미 저장된 기억을 서버를 다시 켤 때 시작하는 정리 작업이 지운다. 간격만 줄인다.
        begin = checkpoint.RuntimeStore.start_ttl_sweeper
        monkeypatch.setattr(
            checkpoint.RuntimeStore, "start_ttl_sweeper", partialmethod(begin, 0.001)
        )
        async with checkpoint.open_storage() as storage:
            store = storage.store
            async with asyncio.timeout(10):
                while EXPIRED.text in await texts(store, owner) or await texts(store, other):
                    await asyncio.sleep(0.02)
            assert await texts(store, owner) == {VALID.text, FOREVER.text}
            assert await store.aget(("memories_note",), str(owner.user_id))
            await store.adelete(("memories_note",), str(owner.user_id))

    asyncio.run(scenario())


def test_sweep_skips_locked_memory_without_exposing_it_or_skipping_another_scope():
    owner = scope()
    other = owner.model_copy(update={"account_id": uuid4()})

    async def scenario():
        async with checkpoint.open_storage() as storage:
            store = storage.store
            first, second = MemoryStore(store, owner), MemoryStore(store, other)
            run = uuid4()
            await first.remember(run, [EXPIRED, VALID])
            await second.remember(run, [EXPIRED, FOREVER])
            async with store.conn.connection() as conn, conn.transaction():
                await conn.execute(
                    "SELECT key FROM store WHERE prefix=%s AND value->>'text'=%s FOR UPDATE",
                    (".".join(first.namespace), EXPIRED.text),
                )
                assert await store.sweep_ttl() >= 1
                assert await texts(store, owner) == {EXPIRED.text, VALID.text}
                assert list((await first.load_active(at=datetime.now(UTC))).values()) == [VALID]
                assert await texts(store, other) == {FOREVER.text}
            assert await store.sweep_ttl() >= 1
            assert await texts(store, owner) == {VALID.text}

    asyncio.run(scenario())


def test_bad_timestamp_does_not_block_deletion_of_other_memories():
    owner = scope()

    async def scenario():
        async with checkpoint.open_storage() as storage:
            prefix, pool = memory_rows(storage.store, owner)
            async with (
                pool.connection() as conn,
                conn.transaction(force_rollback=True),
            ):
                invalid = {
                    "bad",
                    "2020-02-31T00:00:00Z",
                    "2020-03-01T24:00:00Z",
                    "2020-03-01T23:59:60Z",
                    "-infinity",
                    "2001-01-01",
                }
                for value in invalid:
                    await conn.execute(
                        "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s)",
                        (prefix, value, Jsonb({"expires_at": value})),
                    )
                await conn.execute(
                    "INSERT INTO store (prefix, key, value) SELECT %s, n::text, %s "
                    "FROM generate_series(1, 101) n",
                    (prefix, Jsonb(EXPIRED.model_dump(mode="json"))),
                )
                # 같은 키를 가진 하위 경로는 이 사용자의 기억이 아니다.
                child = prefix + ".child"
                await conn.execute(
                    "INSERT INTO store (prefix, key, value) VALUES (%s, '1', %s)",
                    (child, Jsonb(EXPIRED.model_dump(mode="json"))),
                )
                assert await delete_expired_memories(conn) >= 101
                rows = await conn.execute(
                    "SELECT prefix, key FROM store WHERE prefix IN (%s, %s)", (prefix, child)
                )
                kept = {(prefix, key) for key in invalid} | {(child, "1")}
                assert {(row["prefix"], row["key"]) for row in await rows.fetchall()} == kept

    asyncio.run(scenario())


def test_deletion_while_loading_does_not_skip_a_valid_memory():
    owner = scope()

    async def scenario():
        async with checkpoint.open_storage() as storage:
            store = storage.store
            memories = MemoryStore(store, owner)
            await memories.remember(uuid4(), [FOREVER])
            old = [EXPIRED.model_copy(update={"text": f"만료 {i}"}) for i in range(500)]
            await memories.remember(uuid4(), old)
            # 병렬 연결에서 삭제가 아직 커밋되지 않은 동안에도 같은 목록이어야 한다.
            async with store.conn.connection() as conn, conn.transaction():
                assert await delete_expired_memories(conn) >= len(old)
                assert len(await memories.load()) == len(old) + 1
                active = await memories.load_active(at=datetime.now(UTC))
                assert list(active.values()) == [FOREVER]
            assert await memories.load() == active

    asyncio.run(scenario())


def test_deletion_agrees_with_reading_at_the_boundary():
    owner = scope()

    async def scenario():
        async with checkpoint.open_storage() as storage:
            prefix, pool = memory_rows(storage.store, owner)
            async with pool.connection() as conn, conn.transaction():
                # 트랜잭션 안에서는 now()가 바뀌지 않는다.
                now = (await (await conn.execute("SELECT now() AS at")).fetchone())["at"]
                kept = set()
                for zone in (SEOUL, UTC):
                    for tick in (-1, 0, 1):
                        key = f"{zone}{tick}"
                        end = (now + timedelta(microseconds=tick)).astimezone(zone)
                        memory = EXPIRED.model_copy(update={"expires_at": end})
                        kept |= {key} if is_active(memory, now) else set()
                        await conn.execute(
                            "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s)",
                            (prefix, key, Jsonb(memory.model_dump(mode="json"))),
                        )
                assert await delete_expired_memories(conn) >= 4
                rows = await conn.execute("SELECT key FROM store WHERE prefix = %s", (prefix,))
                assert {row["key"] for row in await rows.fetchall()} == kept
                assert len(kept) == 2

    asyncio.run(scenario())


def test_old_rows_keep_their_deadline_and_saved_evidence():
    owner = scope()
    stored = (
        r'{"text": "\ud55c\uae00 \"인용\" C:\\temp\n끝", "source": "chat:1", '
        r'"expires_at": 4102444800.25, "about_user": true}'
    )
    end = datetime(2100, 1, 1, microsecond=250_000, tzinfo=UTC)
    before = end - timedelta(microseconds=1)
    text = '한글 "인용" C:\\temp\n끝'
    expected = {"old": Memory(text=text, source="chat:1", expires_at=end, about_user=True)}
    # 이미 저장된 근거의 버전이다. 계산 결과가 바뀌면 승인 대기 중인 근거가 무효가 된다.
    version = hashlib.sha256(
        (
            r'2025-03-04T05:06:07.000089+00:00:{"text":"한글 \"인용\" C:\\temp\n끝",'
            r'"source":"chat:1","expires_at":"2100-01-01T00:00:00.250000Z","about_user":true}'
        ).encode()
    ).hexdigest()

    async def scenario():
        async with checkpoint.open_storage() as storage:
            prefix, pool = memory_rows(storage.store, owner)
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO store (prefix, key, value, updated_at) "
                    "VALUES (%s, 'old', %s::jsonb, '2025-03-04T05:06:07.000089Z')",
                    (prefix, stored),
                )

        async with checkpoint.open_storage() as storage:
            evidence = Evidence(scope=owner, versions={"old": version})
            basis = MemoryInput(storage.store, evidence, lambda: before)
            assert await basis.refresh() == expected
            assert await basis.store.load_active(at=end, keys=["old"]) == {}
            prefix, pool = memory_rows(storage.store, owner)
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE store SET updated_at = updated_at + interval '1 microsecond' "
                    "WHERE prefix=%s",
                    (prefix,),
                )
            with pytest.raises(MemoryReduced):
                await basis.verify()
            assert await basis.store.load() == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("tool", ["panel", "worker"])
def test_lab_keeps_memories_for_moving_the_clock_back(tool):
    owner = scope()

    async def sweep(store):
        await MemoryStore(store, owner).remember(uuid4(), [EXPIRED])
        await store.sweep_ttl()
        assert await texts(store, owner) == {EXPIRED.text}

    async def replay():
        async with worker.open_target(None, "run", str(uuid4())) as (target, _):
            await sweep(target.store)

    async def product():
        async with checkpoint.open_storage() as storage:
            await sweep(storage.store)

    if tool == "worker":
        asyncio.run(replay())
    else:
        with TestClient(panel.create_app()):
            asyncio.run(product())

    async def after():
        async with checkpoint.open_storage() as storage:
            await storage.store.sweep_ttl()
            assert not await texts(storage.store, owner)

    asyncio.run(after())
