"""사용자는 자기 기억만 보고 하나씩 고치거나 지운다. 실제 모델을 호출하지 않는다."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.contracts import Memory
from app.core import gateway
from app.main import create_app
from app.memory.conversation import use_memory
from app.memory.extraction import Judgement
from app.memory.store import ConsentRequired, MemoryStore
from app.playground import scope_for
from tests.memory.test_conversation import Script, task_for
from tests.runtime.api_helpers import HOST, local_client, shared_proxy, web
from tools.memory_lab import db

PATH = "/runs/memory"
DISPLAY = f"{PATH}?view=display"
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


def test_display_returns_all_active_memories_or_none_over_the_limit(database):
    now = datetime.now(UTC)
    ended = FRIEND.model_copy(update={"expires_at": now - timedelta(days=1)})
    recent = HEALTH.model_copy(update={"expires_at": now + timedelta(days=1)})
    other = ME.model_copy(update={"account_id": uuid4()})
    rows = [Memory(text=f"기억 {i}", source=f"chat:{i}") for i in range(99)]
    with local_client() as client:
        on_server(client, save, ME, ended)
        on_server(client, save, other, SEAT)
        assert client.get(DISPLAY).json() == {"items": []}

        on_server(client, save, ME, *rows)
        on_server(client, save_sensitive, ME, recent)
        response = client.get(DISPLAY)
        assert response.status_code == 200
        assert response.json() == {
            "items": [
                {
                    "text": recent.text,
                    "sensitive": True,
                    "expires_at": recent.model_dump(mode="json")["expires_at"],
                },
                *(
                    {"text": row.text, "sensitive": False, "expires_at": None}
                    for row in reversed(rows)
                ),
            ]
        }

        on_server(client, save, ME, COWORKER)
        response = client.get(DISPLAY)
        assert response.status_code == 409
        assert response.json() == {"detail": "기억이 많아 한 번에 표시할 수 없습니다."}
        full = shown(client)
        assert len(full) == 101
        assert full[COWORKER.text]["memory_id"]
        assert full[COWORKER.text]["content"] == COWORKER.text
        assert shown(client, params={"view": "full"}) == full

        response = client.get(PATH, params={"view": "invalid-private-input"})
        assert response.status_code == 422
        assert "invalid-private-input" not in response.text


def test_display_limit_counts_encoded_bytes_and_never_truncates(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with local_client() as client:
        row = Memory(text='한글과 "따옴표"가 있는 글', source="chat:1")
        on_server(client, save, ME, row)
        body = client.get(DISPLAY).content
        assert json.loads(body)["items"][0]["text"] == row.text
        monkeypatch.setattr("app.memory.router.DISPLAY_MAX_BYTES", len(body))
        assert client.get(DISPLAY).content == body
        monkeypatch.setattr("app.memory.router.DISPLAY_MAX_BYTES", len(body) - 1)
        response = client.get(DISPLAY)
        assert response.status_code == 406
        assert set(response.json()) == {"detail"}
        assert "따옴표" not in response.text
        assert shown(client)[row.text]["content"] == row.text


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
            "content",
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
            for response in (client.get(PATH), client.get(DISPLAY), client.delete(url)):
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
        assert client.get(DISPLAY).status_code == 403
        assert client.delete(url, headers={"X-Hearts-User": "dev2"}).status_code == 403
        assert list(shown(client, headers=web("dev2")).values()) == [yours]
        assert client.delete(url, headers=web("dev2")).status_code == 204
        assert list(shown(client, headers=web("dev1")).values()) == [mine]
        assert shown(client, headers=web("dev2")) == {}


class Judge(Script):
    """고친 글을 대본대로 분류한다."""

    sensitive: bool = False
    about_user: bool = True

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(json.loads(messages[-1].text))
        if self.errors and (error := self.errors.pop(0)):
            raise error
        args = {"about_user": self.about_user, "sensitive": self.sensitive}
        call = {"name": self.tool, "args": args, "id": "c1"}
        return self._reply(AIMessage(content="", tool_calls=[call]))


@pytest.fixture
def judge(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    model = Judge(seen=[], errors=[])
    monkeypatch.setattr(gateway, "build", lambda role, routes: model)
    return model


def put(client, item, text, **kwargs):
    return client.put(f"{PATH}/{item['memory_id']}", json={"text": text}, **kwargs)


async def records(storage, owner):
    return await MemoryStore(storage.store, owner).load()


def test_edit_replaces_the_words_and_keeps_everything_else(database, judge):
    day = " (2026-12-24 목요일에 한 말)"
    until = datetime.now(UTC) + timedelta(days=3)
    old = Memory(text="회의는 오전이 좋아" + day, source="game:7@1", expires_at=until)
    with local_client() as client:
        on_server(client, save, ME, SEAT, old, FRIEND)
        before = shown(client)
        assert before[old.text]["content"] == "회의는 오전이 좋아"
        event = asyncio.Event()
        client.app_state["storage"].widget_events[ME] = event

        response = put(client, before[old.text], "  회의는 오후가 좋아\n")
        assert response.status_code == 200, response.text
        new = "회의는 오후가 좋아" + day
        # 모델에는 고친 글만 보낸다.
        assert judge.seen == [{"text": "회의는 오후가 좋아"}]
        assert event.is_set()
        after = shown(client)
        assert list(after) == [FRIEND.text, new, SEAT.text]
        assert after[new] == response.json()
        assert after[new]["memory_id"] != before[old.text]["memory_id"]
        assert after[new]["about_user"] and not after[new]["sensitive"]
        (saved,) = [m for m in on_server(client, records, ME).values() if m.text == new]
        assert saved == old.model_copy(update={"text": new, "about_user": True})
        assert on_server(client, answered_with, ME) == {SEAT.text, new, FRIEND.text}
        # 응답을 잃고 다시 보내도 두 번 저장하지 않는다.
        assert put(client, before[old.text], "회의는 오후가 좋아").status_code == 404
        # 바뀐 것이 없으면 모델을 부르지 않는다.
        assert put(client, after[new], "회의는 오후가 좋아").json() == after[new]
        assert len(judge.seen) == 1

    if database:
        with local_client() as client:
            assert shown(client) == after


def test_the_first_run_cannot_bring_the_old_words_back(database, judge):
    run_id = uuid4()

    async def replay(storage):
        await MemoryStore(storage.store, ME).remember(run_id, [SEAT])

    with local_client() as client:
        on_server(client, replay)
        assert put(client, shown(client)[SEAT.text], "복도 자리가 좋아").status_code == 200
        on_server(client, replay)
        assert list(shown(client)) == ["복도 자리가 좋아"]


def test_sensitive_words_need_consent_and_follow_withdrawal(database, judge):
    judge.sensitive = True

    async def decide(storage, agreed):
        await MemoryStore(storage.store, ME).decide_consent(agreed, at=datetime.now(UTC))

    with local_client() as client:
        on_server(client, save, ME, SEAT, FRIEND)
        item = shown(client)[SEAT.text]
        response = put(client, item, HEALTH.text)
        assert response.status_code == 409 and "땅콩" not in response.text
        assert shown(client)[SEAT.text] == item

        on_server(client, decide, True)
        assert put(client, item, HEALTH.text).json()["sensitive"]
        assert list(shown(client)) == [FRIEND.text, HEALTH.text]
        # 민감하지 않게 고친 글은 동의를 철회해도 남는다.
        judge.sensitive = False
        assert not put(client, shown(client)[HEALTH.text], SEAT.text).json()["sensitive"]
        judge.sensitive = True
        assert put(client, shown(client)[FRIEND.text], HEALTH.text).status_code == 200
        on_server(client, decide, False)
        assert list(shown(client)) == [SEAT.text]


@pytest.mark.parametrize("text", ["", "   ", "가" * 4001, "비밀번호는 hunter2!야"])
def test_refused_words_are_not_sent_or_saved(database, judge, text):
    with local_client() as client:
        on_server(client, save, ME, SEAT)
        item = shown(client)[SEAT.text]
        response = put(client, item, text)
        assert response.status_code == 422, response.text
        assert "hunter2" not in response.text and "가가" not in response.text
        assert not judge.seen
        assert shown(client) == {SEAT.text: item}


def test_nothing_changes_when_the_edit_cannot_be_judged(database, judge, monkeypatch):
    with local_client() as client:
        on_server(client, save, ME, SEAT)
        item = shown(client)[SEAT.text]
        judge.errors[:] = [RuntimeError(HEALTH.text)]
        response = put(client, item, HEALTH.text)
        assert response.status_code == 503 and "땅콩" not in response.text
        assert shown(client) == {SEAT.text: item}

        async def slow(text, usage):
            await asyncio.sleep(5)

        with monkeypatch.context() as patch:
            patch.setattr("app.memory.router.judge", slow)
            patch.setattr("app.memory.router.JUDGE_TIMEOUT", 0.01)
            assert put(client, item, HEALTH.text).status_code == 503
        assert shown(client) == {SEAT.text: item}

        seen = len(judge.seen)
        with monkeypatch.context() as patch:
            patch.setattr("app.runtime.runs.MAX_ACTIVE", 0)
            assert put(client, item, "복도 자리가 좋아").status_code == 429
            patch.setenv("HEARTS_MEMORY", "0")
            assert put(client, item, "복도 자리가 좋아").status_code == 409
        assert len(judge.seen) == seen
        # 실패한 요청이 실행 한도를 계속 차지하지 않는다.
        for i in range(10):
            judge.errors[:] = [RuntimeError()]
            assert put(client, item, f"자리 {i}").status_code == 503
        assert put(client, item, "복도 자리가 좋아").status_code == 200


@pytest.mark.parametrize("change", ["delete", "edit", "withdraw"])
def test_a_change_during_the_judgement_wins(database, judge, monkeypatch, change):
    with local_client() as client:
        on_server(client, save, ME, FRIEND)
        on_server(client, save_sensitive, ME, HEALTH)
        item = shown(client)[HEALTH.text]
        memories = MemoryStore(client.app_state["storage"].store, ME)

        async def meanwhile(text, usage):
            (key,) = [k for k, m in (await memories.load()).items() if m.text == HEALTH.text]
            if change == "delete":
                await memories.forget([key])
            elif change == "edit":
                consent = await memories.consent()
                other = HEALTH.model_copy(update={"text": "나는 새우 알레르기가 있어"})
                await memories.replace(key, other, sensitive=True, consent=consent)
            else:
                await memories.decide_consent(False, at=datetime.now(UTC))
            return Judgement(about_user=True, sensitive=True)

        monkeypatch.setattr("app.memory.router.judge", meanwhile)
        response = put(client, item, "나는 호두 알레르기가 있어")
        assert response.status_code == (409 if change == "withdraw" else 404)
        left = ["나는 새우 알레르기가 있어"] if change == "edit" else []
        assert list(shown(client)) == [*left, FRIEND.text]


def test_a_memory_that_expires_during_the_judgement_is_not_renewed(database, judge, monkeypatch):
    until = datetime.now(UTC) + timedelta(seconds=2)
    ending = Memory(text="지금은 회의 중", source="chat:9", expires_at=until)

    async def wait(text, usage):
        await asyncio.sleep((until - datetime.now(UTC)).total_seconds() + 0.05)
        return Judgement(about_user=True, sensitive=False)

    with local_client() as client:
        on_server(client, save, ME, ending)
        item = shown(client)[ending.text]
        monkeypatch.setattr("app.memory.router.judge", wait)
        assert put(client, item, "지금은 식사 중").status_code == 404
        assert shown(client) == {}
        assert on_server(client, stored, ME) == {ending.text}


def test_an_edit_and_a_withdrawal_at_once_leave_no_sensitive_memory(database):
    async def race(storage):
        memories = MemoryStore(storage.store, ME)
        for _ in range(20):
            consent = await memories.decide_consent(True, at=datetime.now(UTC))
            await memories.remember(uuid4(), [SEAT])
            (key,) = await memories.load()
            changed, _ = await asyncio.gather(
                memories.replace(key, HEALTH, sensitive=True, consent=consent),
                memories.decide_consent(False, at=datetime.now(UTC)),
                return_exceptions=True,
            )
            left = await memories.load()
            if isinstance(changed, ConsentRequired):
                # 저장하지 않았으면 옛 글이 그대로 남는다.
                assert left == {key: SEAT}
            else:
                assert isinstance(changed, str) and left == {}
            await memories.forget(left)

    with local_client() as client:
        on_server(client, race)


def test_one_user_cannot_edit_the_memory_of_another(monkeypatch, judge):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    proxy = shared_proxy(monkeypatch)
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        on_server(client, save, scope_for("basic", "dev2"), SEAT)
        (yours,) = shown(client, headers=web("dev2")).values()
        assert put(client, yours, "바꾼 글", headers=web("dev1")).status_code == 404
        assert put(client, yours, "바꾼 글", headers={"X-Hearts-User": "dev2"}).status_code == 403
        assert not judge.seen
        assert list(shown(client, headers=web("dev2")).values()) == [yours]
