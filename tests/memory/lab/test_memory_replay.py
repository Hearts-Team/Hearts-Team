"""사용자가 지운 말의 재전송과 사용자의 새 발화는 다르다. 모델은 호출하지 않는다."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.contracts import Memory, TaskStatus
from app.memory.store import MemoryStore
from app.runtime import checkpoint, runs
from tests.memory.lab import test_mc27 as mc
from tests.memory.test_conversation import NOW, said, scope
from tools.memory_lab import db

pytestmark = pytest.mark.memory_db
PHRASE = "나는 아침 자리를 선호해"


@pytest.fixture
def server(monkeypatch):
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        monkeypatch.setenv("HEARTS_MEMORY", "1")
        monkeypatch.setattr(checkpoint, "RuntimeStore", mc.PostgresStore)
        world = mc.World(monkeypatch)
        monkeypatch.setattr(world, "connect", checkpoint.open_storage)
        yield world


def test_replaying_the_saved_plan_does_not_undo_a_later_deletion(server):
    async def scenario():
        async with server.open():
            store = server.storage.store
            found = await mc.seed(store, server.owner, mc.Y)
            remember = MemoryStore.remember

            async def stop_after_commit(self, *args):
                await remember(self, *args)
                await store.hang()

            server.patch.setattr(MemoryStore, "remember", stop_after_commit)
            server.use(mc.model(remember=[said(PHRASE)], asked=True))
            run = runs.Run(PHRASE + ". 기억해 줘", "bedrock", server.owner, storage=server.storage)
            await mc.poll(lambda: store.hung)
            await run.suspend()
            server.patch.setattr(MemoryStore, "remember", remember)
            record = json.loads(await server.record(run))
            assert record["memory_note"] is None
            (remembered,) = record["memory_plan"]["remember"]
            snapshot = await found.load()
            (key,) = [k for k, m in snapshot.items() if m.model_dump(mode="json") == remembered]
            assert await MemoryStore(store, server.owner).forget([key]) == [key]
            assert await server.memories() == [mc.Y]

        again = server.use(mc.model())
        async with server.open():
            restored = await server.reopen(run)
            assert (await mc.finish(restored)).status == TaskStatus.COMPLETED
            assert again.count("Extraction") == 0
            assert await server.memories() == [mc.Y]
            assert "1건을 저장했습니다" not in restored.memory_note
            assert all(remembered["text"] not in body for _, body in again.full)

    asyncio.run(scenario())


def test_same_run_other_words_other_scopes_and_new_utterances_are_not_blocked(server):
    owner, event, fresh = server.owner, uuid4(), uuid4()
    x = Memory(text=PHRASE, source=f"chat:{event}", about_user=True)
    newer = x.model_copy(update={"source": f"chat:{fresh}"})
    others = [
        owner.model_copy(update={f: uuid4()}) for f in ("account_id", "assistant_id", "user_id")
    ]

    async def scenario():
        async with server.open():
            store = MemoryStore(server.storage.store, owner)
            await store.remember(event, [x])
            (key,) = await store.load()
            assert await store.forget([key]) == [key]
            assert await store.forget([key]) == [key]
        async with server.open():
            store = MemoryStore(server.storage.store, owner)
            await store.remember(event, [x, mc.Y])
            await store.remember(fresh, [newer, newer])
            assert list((await store.load_active(at=NOW)).values()) == [mc.Y, newer]
            assert not await server.storage.store.aget(store.namespace, key)
            for other in others:
                separate = MemoryStore(server.storage.store, other)
                await separate.remember(event, [x])
                assert await separate.load() == {key: x}

    asyncio.run(scenario())


@pytest.mark.parametrize("after_commit", [False, True])
def test_delayed_write_cannot_revive_a_deleted_memory(server, after_commit):
    async def scenario():
        async with server.open(), checkpoint.open_storage() as other:
            event = uuid4()
            a = MemoryStore(server.storage.store, server.owner)
            b = MemoryStore(other.store, server.owner)
            await a.remember(event, [mc.X])
            (key,) = await a.load()
            started, resume = asyncio.Event(), asyncio.Event()
            remember = a.remember

            async def delayed(*args):
                if after_commit:
                    await remember(*args)
                started.set()
                await resume.wait()
                if not after_commit:
                    await remember(*args)

            server.patch.setattr(a, "remember", delayed)
            async with asyncio.timeout(5):
                task = asyncio.create_task(a.remember(event, [mc.X]))
                await started.wait()
                assert await b.forget([key]) == [key]
                resume.set()
                await task
            assert await b.load() == {}
            assert await b.store.aget(b.namespace, key) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["before", "reply-lost", "cancel-after", "unreadable"])
def test_ambiguous_delete_does_not_turn_failure_into_success(server, fault):
    async def scenario():
        event = uuid4()
        async with server.open():
            store = server.storage.store
            found = MemoryStore(store, server.owner)
            await found.remember(event, [mc.X])
            (key,) = await found.load()
            if fault == "cancel-after":
                store.hang_delete = 1
                task = asyncio.create_task(found.forget([key]))
                await mc.poll(lambda: store.hung)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                store.applied = fault == "reply-lost"
                store.fail_delete = 1
                store.unreadable = fault == "unreadable"
                if store.unreadable:
                    with pytest.raises(RuntimeError):
                        await found.forget([key])
                else:
                    assert await found.forget([key]) == ([key] if store.applied else [])
            assert store.deletes == 1
        async with server.open():
            found = MemoryStore(server.storage.store, server.owner)
            await found.remember(event, [mc.X])
            expected = {} if fault in ("reply-lost", "cancel-after") else {key: mc.X}
            assert await found.load() == expected

    asyncio.run(scenario())


def test_opaque_key_is_not_an_alias_of_the_plain_key(server):
    async def scenario():
        async with server.open():
            store = server.storage.store
            found = MemoryStore(store, scope())
            event = uuid4()
            await found.remember(event, [mc.X])
            (key,) = await found.load()
            sensitive = "sensitive:" + key
            await store.aput(
                found.namespace, sensitive, mc.Y.model_dump(mode="json"), index=False, ttl=None
            )
            assert await found.forget([sensitive]) == [sensitive]
            await found.remember(event, [mc.X])
            assert await found.load() == {key: mc.X}
            async with store.conn.connection() as conn:
                result = await conn.execute(
                    "SELECT prefix, value, expires_at, ttl_minutes FROM store WHERE key = %s",
                    (hashlib.sha256(sensitive.encode()).hexdigest(),),
                )
                (row,) = await result.fetchall()
            assert not row["prefix"].startswith("memories.")
            assert row["value"] == {} and row["expires_at"] is None and row["ttl_minutes"] is None

    asyncio.run(scenario())
