"""실제 라우터와 Playground를 사용하는 Runtime HTTP 테스트 준비."""

import json
import secrets
import time
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.developer_keys import keys
from app.main import create_app
from app.runtime.router import router

HOST = "192.0.2.10"
MANAGE = "/developer/keys"


def local_client():
    from app.playground import app

    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234))


def client_for(owner, storage, restored):
    """인증을 마친 소유자와 서버 시작 시 복원한 실행을 실제 라우터에 전달한다."""
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def state(request, call_next):
        request.state.scope = owner
        request.state.storage = storage
        request.state.runs = restored
        return await call_next(request)

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


async def decide(client, run, approve):
    return await client.post(
        f"/runs/{run.id}/decision",
        json={"approval_id": str(run.approval.approval_id), "approve": approve},
    )


def run_client(run, storage):
    return client_for(run.task.scope, storage, {run.id: run})


def stream_result(events):
    """SSE 스트림에서 마지막 결과 이벤트를 읽는다."""
    _, marker, payload = events.rpartition("event: result\ndata: ")
    assert marker, "실행 결과 이벤트가 없습니다."
    return json.loads(payload)


def wait_for_run(client, path, status, *, headers=None, timeout=3, interval=0.01):
    """실행 중인 동안만 기다린다. 다른 상태로 끝나면 즉시 실패한다."""
    deadline = time.monotonic() + timeout
    while True:
        reply = client.get(path, headers=headers)
        # 서버를 다시 켠 직후처럼 상태를 저장하는 중에는 중간 화면 대신 503을 준다.
        if reply.status_code == 503 and time.monotonic() < deadline:
            time.sleep(interval)
            continue
        view = reply.raise_for_status().json()
        if view["status"] == status:
            return view
        assert view["status"] == "running", view["status"]
        assert time.monotonic() < deadline, f"{status} 대기 시간 초과"
        time.sleep(interval)


def shared_proxy(monkeypatch):
    secret = secrets.token_hex(32)
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("PLAYGROUND_HOST", HOST)
    monkeypatch.setenv("PLAYGROUND_PROXY_KEY", secret)
    return {"X-Forwarded-Proto": "https", "X-Hearts-Proxy-Key": secret}


def shared_client(proxy):
    return TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy)


def web(user="dev1"):
    return {"Origin": f"https://{HOST}", "X-Hearts-User": user}


def issue(client, user="dev1"):
    response = client.post(MANAGE, headers=web(), json={"developer": user})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def login(client, item):
    headers = {"Origin": f"https://{HOST}", "X-API-Key": item["api_key"]}
    assert client.post("/login", headers=headers).status_code == 204


def expire_keys(engine, where, *, age=timedelta(minutes=1)):
    with engine.begin() as conn:
        conn.execute(keys.update().where(where).values(expires_at=datetime.now(UTC) - age))
