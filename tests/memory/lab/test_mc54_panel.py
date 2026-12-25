"""기억 패널이 저장된 기억과 모델에 실제로 보낸 글을 그대로 보여 주는지 확인한다. 실제 모델을 호출하지 않는다."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.contracts import Memory
from app.memory.store import MemoryStore
from app.playground import app as product
from app.playground import scope_for
from app.runtime import checkpoint, router, runs
from tests.memory.test_conversation import Script, said
from tools.memory_lab import panel

SPICY = "나는 매운 걸 못 먹어"


@pytest.fixture
def lab(monkeypatch):
    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    monkeypatch.setattr(router, "open_storage", same)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    for name in ("KAT_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "PUBLIC_DATA_SERVICE_KEY"):
        monkeypatch.delenv(name, raising=False)

    def ask(message, **script):
        model = Script(seen=[], **script)
        monkeypatch.setattr(runs, "build_model", lambda mode: model)
        start = client.post("/runs", json={"message": message, "mode": "bedrock"})
        result = client.get(f"/runs/{start.json()['run_id']}/events").text
        return model, json.loads(result.split("event: result\ndata: ")[-1])

    def store(*memories):
        found = MemoryStore(storage.store, scope_for("local", "local"))
        asyncio.run(found.remember(uuid4(), memories))

    with TestClient(
        panel.create_app(), base_url="http://localhost", client=("127.0.0.1", 1234)
    ) as client:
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
