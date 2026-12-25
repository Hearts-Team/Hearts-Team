"""기억 패널이 저장된 기억과 모델에 실제로 보낸 글을 그대로 보여 주는지 확인한다. 실제 모델을 호출하지 않는다."""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.contracts import Memory
from app.memory import conversation
from app.memory.store import MemoryStore
from app.playground import app as product
from app.playground import scope_for
from app.runtime import checkpoint, router, runs
from tests.memory.test_conversation import Script, said
from tools.memory_lab import panel

SPICY = "나는 매운 걸 못 먹어"


def connect():
    return TestClient(panel.create_app(), base_url="http://localhost", client=("127.0.0.1", 1234))


@pytest.fixture
def storage(monkeypatch):
    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    monkeypatch.setattr(router, "open_storage", same)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    for name in ("KAT_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "PUBLIC_DATA_SERVICE_KEY"):
        monkeypatch.delenv(name, raising=False)
    return storage


@pytest.fixture
def lab(storage, monkeypatch):
    def ask(message, **script):
        model = Script(seen=[], **script)
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        start = client.post("/runs", json={"message": message, "mode": "bedrock"})
        result = client.get(f"/runs/{start.json()['run_id']}/events").text
        return model, json.loads(result.split("event: result\ndata: ")[-1])

    def store(*memories):
        found = MemoryStore(storage.store, scope_for("local", "local"))
        asyncio.run(found.remember(uuid4(), memories))

    with connect() as client:
        client.ask, client.store = ask, store
        client.state = lambda: client.get("/memory-lab/state").json()
        yield client


def test_panel_shows_stored_memories_and_exactly_what_the_model_received(lab):
    past = datetime.now(UTC) - timedelta(days=1)
    lab.store(Memory(text="지난주만 10시", source="chat:old", expires_at=past, about_user=True))
    lab.ask(SPICY, remember=[said(SPICY)])
    first = lab.state()
    assert first["run"]["memory"] == "on" and first["run"]["used"] == []
    new = next(m for m in first["memories"] if SPICY in m["text"])
    assert new["new"] and not new["used"] and not new["expired"]

    model, _ = lab.ask("저녁 골라 줘")
    state = lab.state()
    (used,) = state["run"]["used"]
    assert SPICY in used["text"]
    marks = {m["text"]: (m["used"], m["expired"]) for m in state["memories"]}
    assert marks == {used["text"]: (True, False), "지난주만 10시": (False, True)}

    received = [text for tool, text in model.seen if tool not in {"Extraction", "Selection"}]
    assert [call[-1]["text"] for call in state["run"]["calls"]] == received
    assert SPICY in received[0] and "지난주만 10시" not in received[0]


def test_switch_stops_saving_and_using_but_keeps_what_is_stored(lab):
    lab.ask(SPICY, remember=[said(SPICY)])
    kept = [m["text"] for m in lab.state()["memories"]]
    assert lab.put("/memory-lab/enabled", json={"enabled": False}).status_code == 204
    assert lab.get("/config").json()["memory_enabled"] is False

    model, _ = lab.ask("나는 창가가 좋아", remember=[said("나는 창가가 좋아")])
    state = lab.state()
    assert not {"Extraction", "Selection"} & {tool for tool, _ in model.seen}
    assert state["run"]["memory"] == "off" and state["run"]["used"] == []
    assert [m["text"] for m in state["memories"]] == kept
    assert SPICY not in json.dumps(state["run"], ensure_ascii=False)

    assert lab.put("/memory-lab/enabled", json={"enabled": True}).status_code == 204
    lab.ask("저녁 골라 줘")
    assert [m["text"] for m in lab.state()["run"]["used"]] == kept


def test_moved_clock_applies_to_saving_choosing_and_answering(lab):
    def move(to):
        return lab.put("/memory-lab/clock", json={"to": to}).status_code

    def ask_time():
        model, _ = lab.ask("메일 요약 몇 시야?")
        run = lab.state()["run"]
        answer = next(text for tool, text in model.seen if not tool)
        return sorted(m["text"][:6] for m in run["used"]), answer

    assert move("2026-12-23T10:00") == 204
    lab.ask("메일 요약은 9시에 해 줘", remember=[said("메일 요약은 9시에 해 줘")])
    week = said("이번 주만 10시에 해 줘", expires_on="2026-12-27")
    lab.ask("이번 주만 10시에 해 줘", remember=[week])
    assert all("2026-12-23 수요일에 한 말" in m["text"] for m in lab.state()["memories"])

    assert move("2026-12-27T23:59:59") == 204
    used, answer = ask_time()
    assert used == ["메일 요약은", "이번 주만 "] and "오늘은 2026-12-27입니다." in answer

    assert move("2026-12-28T00:00") == 204
    assert [m["expired"] for m in lab.state()["memories"]] == [False, True]
    used, answer = ask_time()
    assert used == ["메일 요약은"] and "오늘은 2026-12-28입니다." in answer
    assert lab.state()["run"]["at"] == "2026-12-28T00:00:00+09:00"

    assert move("2026-12-24T00:00") == 204
    assert ask_time()[0] == ["메일 요약은", "이번 주만 "]

    assert move(None) == 204
    assert lab.state()["at"] is None
    assert datetime.now(conversation.SEOUL).date().isoformat() in ask_time()[1]


def test_clock_refuses_bad_times_and_changes_during_an_answer(lab, monkeypatch):
    assert lab.put("/memory-lab/clock", json={"to": "2026-12-28T09:00"}).status_code == 204
    for to in ("0001-01-01T00:00", "9999-12-31T23:59", "2026-12-28T09:00+09:00", "내일"):
        assert lab.put("/memory-lab/clock", json={"to": to}).status_code == 422

    release = threading.Event()

    def slow(mode):
        release.wait(10)
        return Script(seen=[])

    monkeypatch.setattr(runs, "build_model", slow)
    start = lab.post("/runs", json={"message": "안녕", "mode": "bedrock"}).json()
    try:
        assert lab.put("/memory-lab/clock", json={"to": None}).status_code == 409
        assert lab.state()["at"] == "2026-12-28T09:00:00+09:00"
    finally:
        release.set()
    assert "result" in lab.get(f"/runs/{start['run_id']}/events").text
    assert lab.put("/memory-lab/clock", json={"to": None}).status_code == 204


def test_clock_returns_to_real_time_when_the_server_stops(lab):
    with TestClient(
        panel.create_app(), base_url="http://localhost", client=("127.0.0.1", 1)
    ) as client:
        body = {"to": "2026-12-28T09:00"}
        assert client.put("/memory-lab/clock", json=body).status_code == 204
        assert conversation.datetime is not datetime
    assert conversation.datetime is datetime


def test_overlapping_runs_keep_their_own_records(lab, monkeypatch):
    lab.store(Memory(text=SPICY, source="chat:old", about_user=True))
    entered, release = threading.Event(), threading.Event()

    def slow(mode):
        entered.set()
        release.wait(10)
        return Script(seen=[])

    monkeypatch.setattr(runs, "build_model", slow)
    first = lab.post("/runs", json={"message": "먼저 물은 말", "mode": "bedrock"}).json()
    try:
        assert entered.wait(10)
        lab.ask("나중에 물은 말")
        before = lab.state()
    finally:
        release.set()
    assert "result" in lab.get(f"/runs/{first['run_id']}/events").text
    assert before["run"]["question"] == "나중에 물은 말"
    assert before["run"]["memory"] == "on" and len(before["run"]["used"]) == 1
    assert lab.state() == before


def test_restarted_run_does_not_guess_which_memories_were_sent(storage, monkeypatch):
    class Stuck(Script):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            if not self.tool:
                await asyncio.Event().wait()
            return self._generate(messages)

    def store(text):
        memory = Memory(text=text, source="chat:old", about_user=True)
        found = MemoryStore(storage.store, scope_for("local", "local"))
        asyncio.run(found.remember(uuid4(), [memory]))

    store(SPICY)
    monkeypatch.setattr(runs, "build_model", lambda mode: Stuck(seen=[]))
    with connect() as client:
        body = {"to": "2026-12-28T09:00"}
        assert client.put("/memory-lab/clock", json=body).status_code == 204
        start = client.post("/runs", json={"message": "저녁 골라 줘", "mode": "bedrock"}).json()
        deadline = time.monotonic() + 10
        while not client.get("/memory-lab/state").json()["run"]["calls"]:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    store("생선을 좋아해")
    model = Script(seen=[])
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    with connect() as client:
        assert "result" in client.get(f"/runs/{start['run_id']}/events").text
        state = client.get("/memory-lab/state").json()
    assert state["run"]["memory"] == "restored"
    assert state["run"]["used"] == [] and state["run"]["at"] is None
    assert not any(m["used"] for m in state["memories"])
    received = [text for tool, text in model.seen if not tool]
    assert received and [call[-1]["text"] for call in state["run"]["calls"]] == received
    assert SPICY in received[0] and "생선을 좋아해" not in received[0]


def test_failed_selection_is_not_shown_as_no_memories_used(lab):
    lab.store(Memory(text=SPICY, source="chat:old", about_user=True))
    lab.ask("저녁 골라 줘")
    assert lab.state()["run"]["memory"] == "on"
    _, result = lab.ask("점심 골라 줘", errors=[RuntimeError("고장")] * 2)
    assert result["status"] == "failed"
    state = lab.state()
    assert state["run"]["question"] == "점심 골라 줘"
    assert state["run"]["memory"] == "not_sent" and state["run"]["calls"] == []
    assert not any(m["used"] for m in state["memories"])


def test_panel_exists_only_in_the_lab(lab):
    assert "/memory-lab/panel.js" in lab.get("/").text
    assert lab.get("/memory-lab/panel.js").status_code == 200
    assert not [p for p in lab.get("/openapi.json").json()["paths"] if "memory-lab" in p]
    outside = {"Origin": "https://example.org"}
    denied = lab.put("/memory-lab/enabled", json={"enabled": False}, headers=outside)
    assert denied.status_code == 403
    assert lab.get("/config").json()["memory_enabled"] is True

    with TestClient(product, base_url="http://localhost", client=("127.0.0.1", 1)) as client:
        assert "memory-lab" not in client.get("/").text
        assert client.get("/memory-lab/state").status_code == 404
