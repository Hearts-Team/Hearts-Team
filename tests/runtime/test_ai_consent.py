"""가상의 소셜 계정, 서로 다른 로그인 키와 실제 PostgreSQL로 확인한다."""

from uuid import uuid4

import pytest

from app.core.developer_keys import issue
from app.interaction import ai_consent

from .api_helpers import HOST, shared_client
from .run_helpers import DATABASE

PATH = "/api/runs/ai-consent"


def key(engine, owner):
    return {"X-API-Key": issue(engine, owner).api_key}


def choice(agreed, revision=0):
    return {"agreed": agreed, "version": ai_consent.VERSION, "revision": revision}


@pytest.mark.runtime_db
def test_account_consent_across_keys_sessions_restart_and_withdrawal(proxy, engine, monkeypatch):
    monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)
    owner = "google:" + uuid4().hex * 2
    first, second = key(engine, owner), key(engine, owner)
    other = key(engine, "apple:" + uuid4().hex * 2)
    with shared_client(proxy) as client:
        initial = client.get("/api/config", headers=first).raise_for_status().json()["ai_consent"]
        assert initial == {**choice(False), "decided_at": None}
        modern = {"X-Iris-AI-Consent": "3"}
        task = {"message": "합성 인사", "mode": "mock"}
        assert client.post("/api/runs", headers=first | modern, json=task).status_code == 428
        run = client.post("/api/runs", headers=first, json=task)
        assert run.status_code == 202, run.text
        client.get(f"/api/runs/{run.json()['run_id']}/events", headers=first).raise_for_status()
        assert client.put(PATH, json=choice(True)).status_code == 401
        for invalid in ({"user_id": str(uuid4())}, {"agreed": "yes"}, {"revision": -1}):
            assert client.put(PATH, headers=first, json=choice(True) | invalid).status_code == 422
        assert (
            client.put(PATH, headers=first, json=choice(True) | {"version": 1}).status_code == 409
        )
        saved = client.put(PATH, headers=first, json=choice(True)).raise_for_status().json()
        assert saved["agreed"] and saved["decided_at"] and saved["revision"] == 1
        assert client.put(PATH, headers=first, json=choice(True)).json() == saved
        assert client.get("/api/config", headers=second).json()["ai_consent"] == saved
        assert client.get(PATH, headers=other).json() == initial
        assert client.get("/api/runs/record-consent", headers=first).json()["agreed"] is False
        run = client.post("/api/runs", headers=second | modern, json=task)
        assert run.status_code == 202, run.text
        client.get(f"/api/runs/{run.json()['run_id']}/events", headers=second).raise_for_status()
    with shared_client(proxy) as client:
        assert client.get(PATH, headers=second).json() == saved
        origin = {"Origin": f"https://{HOST}"}
        assert client.post("/login", headers=first | origin).status_code == 204
        assert client.get("/config").json()["ai_consent"] == saved
        removed = client.put(PATH, headers=second, json=choice(False, 1)).raise_for_status().json()
        assert not removed["agreed"] and removed["revision"] == 2
        assert client.get(PATH, headers=first).json() == removed
        assert client.post("/runs", headers=origin, json={}).status_code == 428
        assert client.post("/api/runs", headers=first | modern, json=task).status_code == 428
        for path in ("/api/runs", "/api/runs/match", "/api/phone-calls", "/api/runs/abc/answer"):
            assert client.post(path, headers=first, json={}).status_code == 428
        assert client.put(PATH, headers=first, json=choice(True)).status_code == 409
        assert client.put(PATH, headers=first, json=choice(True, 2)).json()["agreed"]
        monkeypatch.setattr(ai_consent, "VERSION", 4)
        assert client.post("/api/runs", headers=first, json={}).status_code == 428


def test_account_consent_never_falls_back_to_ram(proxy, engine, monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with shared_client(proxy) as client:
        headers = key(engine, "google:" + uuid4().hex * 2)
        assert client.get(PATH, headers=headers).status_code == 503
        assert client.put(PATH, headers=headers, json=choice(True)).status_code == 503
        assert client.post("/api/runs", headers=headers, json={}).status_code == 503
