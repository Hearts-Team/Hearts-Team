"""원 실행부를 유지하고 구독 중인 API 프로세스만 종료한다."""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.sync.client import unix_connect

from ..api_helpers import HOST, issue, login, shared_client, wait_for_run, web
from ..run_helpers import until
from ..test_playground_queue import (
    assert_completed_turns,
    assert_resumed_once,
    begin,
    pending_input,
    request,
    turns,
)
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from ..test_playground_websocket import SESSION
from .test_cluster import owner as owner
from .test_cluster import wait_for_turn_end

pytestmark = pytest.mark.runtime_db


class Proxy(httpx.HTTPTransport):
    """브라우저 쪽 HTTPS 요청의 쿠키 정책은 유지하고 내부 Unix 구간은 HTTP로 보낸다."""

    def handle_request(self, request):
        return super().handle_request(
            httpx.Request(
                request.method,
                request.url.copy_with(scheme="http"),
                headers=request.headers,
                stream=request.stream,
                extensions=request.extensions,
            )
        )


@contextmanager
def api(path, proxy):
    env = {
        "PATH": os.environ["PATH"],
        "HEARTS_RUNTIME_DIR": str(path.parent),
        "HEARTS_RUNTIME_ROLE": "api",
        "PLAYGROUND_MODE": "shared",
        "PLAYGROUND_HOST": HOST,
    }
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--uds",
            str(path),
            "--lifespan",
            "on",
            "--ws",
            "websockets-sansio",
            "--no-proxy-headers",
            "--no-access-log",
            "--log-level",
            "error",
        ],
        env=env,
    )
    try:
        deadline = time.monotonic() + 25
        with httpx.Client(
            transport=Proxy(uds=str(path)),
            base_url=f"https://{HOST}",
            headers=proxy | SESSION,
            timeout=10,
        ) as client:
            while True:
                assert process.poll() is None and time.monotonic() < deadline
                try:
                    assert client.get("/health").status_code == 200
                    break
                except httpx.ConnectError:
                    time.sleep(0.05)
            yield process, client
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(5)


@contextmanager
def subscribe(path, client, run_id, **options):
    # WebSocket 라이브러리가 만드는 Upgrade와 Connection 헤더를 중복하지 않는다.
    request = client.build_request("GET", "/runs/ws")
    headers = {
        name: value
        for name, value in request.headers.items()
        if name in {"cookie", "origin", "x-forwarded-proto", "x-hearts-proxy-key"}
    }
    with unix_connect(
        str(path),
        uri=f"ws://{HOST}/runs/ws",
        additional_headers=headers,
        proxy=None,
        subprotocols=["hearts.v1"],
        compression=None,
        open_timeout=6,
        close_timeout=1,
    ) as ws:
        assert ws.subprotocol == "hearts.v1" and json.loads(ws.recv(6))["type"] == "hello"
        ids = {"run_id": run_id, "sub_id": str(uuid4())}
        ws.send(json.dumps({"type": "subscribe", **ids, **options}))
        sync = json.loads(ws.recv(6))
        assert sync["type"] == "sync" and sync["mode"] == "snapshot"
        assert ids.items() <= sync.items() and sync["through"] == 0
        assert sync["view"] == {"status": "waiting_approval"}
        ws.send(json.dumps({"type": "applied", **ids, "seq": 0}))
        yield ws, ids, sync["view_id"]


@pytest.mark.parametrize("action", ["approve", "reject", "cancel"])
def test_resubscribe_after_api_crash_without_duplicate_approval(
    owner, postgres, proxy, monkeypatch, action
):
    portal, cluster, runs = owner
    a, b = (cluster.directory / f"{name}.sock" for name in ("first", "second"))
    with api(a, proxy) as (first, client), api(b, proxy) as (second, replacement):
        login(client, issue(client))
        body = request()
        choice = "reject" if action == "reject" else "approve"
        path, decision, data, model, bank = pending_input(client, body, monkeypatch, choice)
        run_id = path.rsplit("/", 1)[1]
        wait_for_turn_end(portal, runs, run_id)
        with subscribe(a, client, run_id) as (ws, _, view_id):
            assert not bank.sent and model.ainvoke.await_count == 1
            first.kill()
            first.wait(5)
            with pytest.raises(ConnectionClosedError):
                ws.recv(5)

        assert second.poll() is None
        assert replacement.get(path).status_code == 401
        assert replacement.get(path, headers=web("dev2")).status_code == 404
        replacement.cookies.update(client.cookies)
        assert begin(replacement, body) == path
        cursor = {"run_id": run_id, "view_id": view_id, "seq": 0}
        status = "cancelled" if action == "cancel" else "completed"
        with subscribe(b, replacement, run_id, after=cursor) as (ws, ids, fresh):
            assert fresh != view_id
            if action == "cancel":
                assert replacement.post(path + "/cancel").status_code == 200
            else:
                assert replacement.post(decision, json=data).status_code == 200
            late = data | {"approve": True}
            assert replacement.post(decision, json=late).status_code == 409
            for seq in range(1, 65):
                event = json.loads(ws.recv(6))
                assert event["type"] == "event" and event["seq"] == seq
                assert ids.items() <= event.items()
                ws.send(json.dumps({"type": "applied", **ids, "seq": seq}))
                if event["kind"] == "result":
                    assert event["data"]["status"] == status
                    assert event["data"]["result_id"] == run_id
                    with pytest.raises(ConnectionClosedOK):
                        ws.recv(6)
                    break
            else:
                pytest.fail("재구독 뒤 완료 이벤트가 없습니다.")
        assert wait_for_run(replacement, path, status)["run_id"] == run_id
        portal.call(until, lambda: all(row["released"] for row in turns(postgres)))
        if action == "cancel":
            model.ainvoke.assert_awaited_once()
            assert not bank.sent and len(turns(postgres)) == 1
        else:
            assert_completed_turns(postgres, body, 2)
            assert_resumed_once(model, bank, action, data)


def test_api_rejects_incompatible_owner(owner, proxy, monkeypatch):
    _, cluster, _ = owner
    monkeypatch.setattr(cluster, "version", "different")
    with pytest.raises(RuntimeError, match="동일 버전의 원 실행부"), shared_client(proxy):
        pytest.fail("버전이 다른 API가 열렸습니다.")
