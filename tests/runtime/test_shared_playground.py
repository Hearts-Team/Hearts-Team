"""프록시 뒤의 ASGI 앱에 가상 사용자 두 명으로 접속한다."""

import os
import secrets

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

HOST = "192.0.2.10"


def test_shared_requires_explicit_config(monkeypatch):
    monkeypatch.delenv("PLAYGROUND_MODE", raising=False)
    assert "/runs" not in create_app().openapi()["paths"]
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("PLAYGROUND_HOST", HOST)
    monkeypatch.delenv("PLAYGROUND_PROXY_KEY", raising=False)
    with pytest.raises(RuntimeError, match="PLAYGROUND_PROXY_KEY"):
        create_app()


@pytest.fixture
def shared(monkeypatch):
    key = secrets.token_hex(32)
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("PLAYGROUND_HOST", HOST)
    monkeypatch.setenv("PLAYGROUND_PROXY_KEY", key)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    with TestClient(create_app(), base_url=f"http://{HOST}") as client:
        yield (
            client,
            {
                "X-Forwarded-Proto": "https",
                "X-Hearts-User": "dev1",
                "X-Hearts-Proxy-Key": key,
                "Origin": f"https://{HOST}",
            },
        )


def test_proxy_boundary_and_health(shared):
    client, headers = shared
    assert client.get("/health", headers={"host": "127.0.0.1:8000"}).json() == {"status": "ok"}
    for path in ["/", "/config", "/playground.js", "/docs"]:
        assert client.get(path).status_code == 403
    for override in [
        {"Host": "example.org"},
        {"X-Hearts-Proxy-Key": "wrong"},
        {"X-Hearts-User": ""},
        {"X-Forwarded-Proto": "http"},
        {"Origin": "https://example.org"},
    ]:
        denied = client.post("/runs", json={"message": "월요일"}, headers=headers | override)
        assert denied.status_code == 403
    assert "Hearts Agent Playground" in client.get("/", headers=headers).text
    config = client.get("/config", headers=headers)
    assert config.json()["shared"] is True
    assert headers["X-Hearts-Proxy-Key"] not in config.text


def test_shared_server_does_not_accept_an_openai_key(shared, monkeypatch):
    client, headers = shared
    monkeypatch.setenv("OPENAI_API_KEY", "server-key")
    body = {"key": "sk-synthetic-shared-server"}
    assert client.put("/openai-key", json=body, headers=headers).status_code in {404, 405}
    assert client.delete("/openai-key", headers=headers).status_code in {404, 405}
    assert os.environ["OPENAI_API_KEY"] == "server-key"


def test_only_owner_can_read_stream_or_cancel(shared):
    client, owner = shared
    other = owner | {"X-Hearts-User": "dev2"}
    start = client.post("/runs", json={"message": "월요일 일정", "mode": "mock"}, headers=owner)
    assert start.status_code == 202
    path = "/runs/" + start.json()["run_id"]
    assert client.get(path, headers=other).status_code == 404
    assert client.get(path + "/events", headers=other).status_code == 404
    assert client.post(path + "/cancel", headers=other).status_code == 404
    stream = client.get(path + "/events", headers=owner)
    assert "task_completed" in stream.text
    assert client.get(path, headers=owner).json()["status"] == "completed"
