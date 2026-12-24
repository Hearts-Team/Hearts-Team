"""개발 서버에서만 실행 가능한 API를 네트워크 없이 확인한다."""

import asyncio
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app.main import app as service
from app.playground import app
from app.runtime.demo import DemoModel


@pytest.fixture
def client():
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        yield client


def test_mock_trace_replay_and_result(client):
    response = client.post(
        "/runs", json={"message": "월요일과 화요일 일정 알려 줘", "mode": "mock"}
    )
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    path = f"/runs/{run_id}"
    stream = client.get(path + "/events")
    assert stream.headers["content-type"].startswith("text/event-stream")
    data = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    *events, result = data
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    assert {e["run_id"] for e in events} == {run_id}
    assert events[-1]["event_type"] == "task_completed"
    assert [e["tool_outcome"] for e in events if e["event_type"] == "tool_completed"] == [
        "succeeded",
        "succeeded",
    ]
    assert all("tool_outcome" not in e for e in events if e["event_type"] != "tool_completed")
    assert result == client.get(path).json() == client.post(path + "/cancel").json()
    assert result["summary"]["model_calls"] == result["summary"]["tool_calls"] == 2
    assert result["summary"]["input_tokens"] is None
    assert "면접" in result["message"] and "팀 회의" in result["message"]
    assert len(result["lookups"]) == 2
    replay = client.get(path + "/events", headers={"Last-Event-ID": str(len(events))})
    assert replay.text.startswith("event: result")


def test_cancel_during_model_call(client, monkeypatch):
    started = Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(DemoModel, "ainvoke", block)
    run_id = client.post("/runs", json={"message": "월요일 일정", "mode": "mock"}).json()["run_id"]
    assert started.wait(2)
    path = f"/runs/{run_id}"
    assert client.get(path).json()["status"] == "running"
    assert client.post(path + "/cancel").json()["status"] == "cancelled"
    assert "task_cancelled" in client.get(path + "/events").text


def test_dev_only_and_invalid_requests(client):
    assert "/runs" not in service.openapi()["paths"]
    assert client.post("/runs", json={"message": " "}).status_code == 422
    assert (
        client.post(
            "/runs", json={"message": "hi"}, headers={"Origin": "https://example.org"}
        ).status_code
        == 403
    )


def test_explicit_bedrock_requires_project_id(client, monkeypatch):
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    assert client.get("/config").json()["bedrock_model"] is None
    run_id = client.post("/runs", json={"mode": "bedrock", "message": "테스트"}).json()["run_id"]
    stream = client.get(f"/runs/{run_id}/events")
    assert "task_failed" in stream.text and "BEDROCK_PROJECT_ID" in stream.text


def test_invalid_default_is_rejected_at_startup(monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo-typo")
    with pytest.raises(ValueError, match="HEARTS_MAIN_MODEL"), TestClient(app):
        pass
