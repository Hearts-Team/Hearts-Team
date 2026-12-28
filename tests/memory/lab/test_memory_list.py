"""사용자는 자기 기억만 보고 하나씩 지운다. 실제 모델을 호출하지 않는다."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.contracts import Memory
from app.main import create_app
from app.memory.conversation import use_memory
from app.memory.store import MemoryStore
from app.playground import scope_for
from tests.memory.test_conversation import Script, task_for
from tests.runtime.api_helpers import HOST, local_client, shared_proxy, web
from tools.memory_lab import db

PATH = "/runs/memory"
ME = scope_for("local", "local")
SEAT = Memory(text="창가 자리가 좋아", source="chat:1", about_user=True)
# 표시명이 같은 두 사람의 기억. 하나를 지워도 다른 하나는 남아야 한다.
FRIEND = Memory(text="지영이는 매운 걸 못 먹어", source="chat:2")
COWORKER = Memory(text="지영이는 <b>매운 걸</b> 좋아해", source="chat:3")
HEALTH = Memory(text="나는 땅콩 알레르기가 있어", source="chat:4", about_user=True)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.memory_db)])
def database(request, monkeypatch):
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)
    if request.param == "memory":
        monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
        yield False
        return
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        # 로컬 화면의 소유자는 늘 같으므로 앞 시험이 남긴 기억을 비운다.
        db.clear(url)
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        yield True


def on_server(client, work, *args):
    """서버와 같은 이벤트 루프에서 서버가 쓰는 저장소로 실행한다."""
    return client.portal.call(work, client.app_state["storage"], *args)


async def save(storage, owner, *memories):
    for memory in memories:
        await MemoryStore(storage.store, owner).remember(uuid4(), [memory])


async def save_sensitive(storage, owner, memory):
    memories = MemoryStore(storage.store, owner)
    consent = await memories.decide_consent(True, at=datetime.now(UTC))
    assert await memories.remember(uuid4(), [], [memory], consent) == (1, 0)


async def stored(storage, owner):
    return {m.text for m in (await MemoryStore(storage.store, owner).load()).values()}


async def answered_with(storage, owner):
    """다음 답변에 넘어가는 기억의 글. 고르는 모델은 받은 기억을 모두 고른다."""
    model = Script(seen=[])
    turn = await use_memory(task_for(owner, "저녁 골라 줘"), uuid4(), model, storage.store)
    return {m.text for m in turn.context.memories}


def shown(client, **kwargs):
    response = client.get(PATH, **kwargs)
    assert response.status_code == 200, response.text
    return {item["text"]: item for item in response.json()["items"]}


def test_only_the_chosen_memory_is_deleted(database):
    now = datetime.now(UTC)
    tomorrow = now + timedelta(days=1)
    diet = Memory(text="이번 주는 채식", source="chat:5", about_user=True, expires_at=tomorrow)
    ended = Memory(text="지난주는 야근", source="chat:6", expires_at=now - timedelta(days=1))
    other = ME.model_copy(update={"account_id": uuid4()})
    with local_client() as client:
        on_server(client, save, ME, SEAT, FRIEND, COWORKER, ended)
        on_server(client, save_sensitive, ME, HEALTH)
        on_server(client, save, ME, diet)
        on_server(client, save, other, Memory(text="다른 계정의 말", source="chat:7"))

        items = shown(client)
        # 최근에 저장한 것이 먼저다. 기간이 끝난 기억과 다른 계정의 기억은 없다.
        assert list(items) == [m.text for m in (diet, HEALTH, COWORKER, FRIEND, SEAT)]
        assert [text for text, item in items.items() if item["sensitive"]] == [HEALTH.text]
        assert {text for text, item in items.items() if item["about_user"]} == {
            diet.text,
            HEALTH.text,
            SEAT.text,
        }
        assert datetime.fromisoformat(items[diet.text]["expires_at"]) == tomorrow
        assert items[SEAT.text]["expires_at"] is None
        assert set(items[SEAT.text]) == {
            "memory_id",
            "text",
            "about_user",
            "sensitive",
            "expires_at",
        }

        event = asyncio.Event()
        client.app_state["storage"].widget_events[ME] = event
        for gone in (FRIEND, HEALTH):
            event.clear()
            url = f"{PATH}/{items[gone.text]['memory_id']}"
            assert client.delete(url).status_code == 204
            assert event.is_set()
            # 응답을 잃고 다시 보내도 다른 기억을 지우지 않는다.
            assert client.delete(url).status_code == 404
        kept = {SEAT.text, COWORKER.text, diet.text}
        assert set(shown(client)) == kept
        assert on_server(client, stored, ME) == kept | {ended.text}
        assert on_server(client, answered_with, ME) == kept
        assert on_server(client, stored, other) == {"다른 계정의 말"}

    if database:
        with local_client() as client:
            again = shown(client)
            assert set(again) == kept
            # 서버를 다시 시작해도 같은 기억은 같은 ID로 지운다.
            assert again[SEAT.text] == items[SEAT.text]


def test_deleting_the_exact_scope_survives_replay_without_touching_a_child(database):
    run_id = uuid4()

    async def save_both(storage):
        memories = MemoryStore(storage.store, ME)
        await memories.remember(run_id, [SEAT])
        (key,) = await memories.load()
        await storage.store.aput(
            (*memories.namespace, "child"), key, FRIEND.model_dump(mode="json")
        )
        return key

    async def replay(storage, key):
        memories = MemoryStore(storage.store, ME)
        await memories.remember(run_id, [SEAT, COWORKER])
        child = await storage.store.aget((*memories.namespace, "child"), key)
        assert Memory.model_validate(child.value) == FRIEND

    with local_client() as client:
        key = on_server(client, save_both)
        items = shown(client)
        assert list(items) == [SEAT.text]
        url = f"{PATH}/{items[SEAT.text]['memory_id']}"
        assert client.delete(url).status_code == 204
        on_server(client, replay, key)
        assert client.delete(url).status_code == 404
        assert list(shown(client)) == [COWORKER.text]
        assert on_server(client, answered_with, ME) == {COWORKER.text}


def test_unconfirmed_results_are_errors_without_the_words(database, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError(HEALTH.text)

    async def unconfirmed(self, keys):
        return []

    with local_client() as client:
        assert client.get(PATH).json() == {"items": []}
        assert client.delete(f"{PATH}/{uuid4()}").status_code == 404
        assert client.delete(f"{PATH}/not-an-id").status_code == 422
        on_server(client, save, ME, HEALTH)
        url = f"{PATH}/{shown(client)[HEALTH.text]['memory_id']}"

        for forget in (fail, unconfirmed):
            with monkeypatch.context() as patch:
                patch.setattr(MemoryStore, "forget", forget)
                response = client.delete(url)
            assert response.status_code == 503 and "땅콩" not in response.text
        with monkeypatch.context() as patch:
            patch.setattr(MemoryStore, "load_active", fail)
            for response in (client.get(PATH), client.delete(url)):
                assert response.status_code == 503 and "땅콩" not in response.text
        # 확인하지 못했던 삭제를 다시 요청하면 지워진다.
        assert client.delete(url).status_code == 204
        assert client.get(PATH).json() == {"items": []}


def test_one_user_cannot_see_or_delete_the_memories_of_another(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    proxy = shared_proxy(monkeypatch)
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        for user in ("dev1", "dev2"):
            on_server(client, save, scope_for("basic", user), SEAT)
        (mine,) = shown(client, headers=web("dev1")).values()
        (yours,) = shown(client, headers=web("dev2")).values()
        assert mine["memory_id"] != yours["memory_id"]

        url = f"{PATH}/{yours['memory_id']}"
        assert client.delete(url, headers=web("dev1")).status_code == 404
        # 로그인하지 않았거나 다른 사이트에서 보낸 요청은 거절한다.
        assert client.get(PATH).status_code == 403
        assert client.delete(url, headers={"X-Hearts-User": "dev2"}).status_code == 403
        assert list(shown(client, headers=web("dev2")).values()) == [yours]
        assert client.delete(url, headers=web("dev2")).status_code == 204
        assert list(shown(client, headers=web("dev1")).values()) == [mine]
        assert shown(client, headers=web("dev2")) == {}
