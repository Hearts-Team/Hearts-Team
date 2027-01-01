"""웹 구독은 실행이나 명령을 만들지 않는다. 실제 두 루프와 앱의 인증 경계를 함께 확인한다."""

from contextlib import ExitStack
from uuid import UUID, uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from .api_helpers import HOST, issue, login, shared_client, stream_result, wait_for_run, web

LOCAL = "ws://localhost/runs/ws"
SHARED = f"wss://{HOST}/runs/ws"
ORIGIN = {"Origin": "http://localhost"}
SESSION = {"Origin": f"https://{HOST}"}


def connect(client, url=LOCAL, headers=ORIGIN, protocols=("hearts.v1",)):
    return client.websocket_connect(url, headers=dict(headers), subprotocols=protocols)


def start(client, route="/runs", headers=None):
    body = {"message": "일정 알려줘", "mode": "mock", "request_id": str(uuid4())}
    start = client.post(route, json=body, headers=headers)
    assert start.status_code == 202
    path = "/runs/" + start.json()["run_id"]
    view = wait_for_run(client, path, "waiting_clarification", headers=headers)
    return path, view, body


def subscribe(socket, run_id, **options):
    assert socket.accepted_subprotocol == "hearts.v1"
    hello = socket.receive_json()
    assert hello["type"] == "hello" and hello["features"] == ["playground.timeline"]
    ids = {"run_id": run_id, "sub_id": str(uuid4())}
    socket.send_json({"type": "subscribe", **ids, **options})
    return ids, socket.receive_json()


def snapshot(socket, run_id, status, **options):
    ids, sync = subscribe(socket, run_id, **options)
    assert sync["type"] == "sync" and sync["mode"] == "snapshot"
    assert "timeline" not in sync
    assert sync["through"] == 0 and sync["view"] == {"status": status}
    assert ids.items() <= sync.items()
    socket.send_json({"type": "applied", **ids, "seq": 0})
    return ids, sync["view_id"]


def unsubscribe(socket, ids):
    # TestClient 종료 시 ASGI를 취소하기 전에 서버 쪽 구독 종료까지 확인한다.
    socket.send_json({"type": "unsubscribe", **ids})
    close = socket.receive()
    assert close["type"] == "websocket.close" and close["code"] == 1000


def result(socket, ids, status):
    for seq in range(1, 65):
        update = socket.receive_json()
        assert update["type"] == "event" and update["seq"] == seq
        assert "timeline" not in update
        assert ids.items() <= update.items()
        socket.send_json({"type": "applied", **ids, "seq": seq})
        if update["kind"] == "result":
            assert update["data"] == {
                "status": status,
                "result_status": "available",
                "result_id": ids["run_id"],
                "result_version": 1,
            }
            assert socket.receive()["type"] == "websocket.close"
            return
    pytest.fail("결과 알림이 없습니다.")


@pytest.mark.parametrize("route", ["/runs", "/runs/read"])
def test_answer_stays_http_and_final_trace_agrees_with_sse(client, route):
    path, view, body = start(client, route)
    run_id = view["run_id"]
    with connect(client) as socket:
        ids, view_id = snapshot(socket, run_id, "waiting_clarification")
        before = client.get(path + "/timeline").raise_for_status().json()
        assert before["view"] == view and before["events"]
        assert client.post(route, json=body).json()["run_id"] == run_id
        question = view["clarification"]
        answer = {
            "question_id": question["question_id"],
            "option_id": question["preview"]["options"][0]["id"],
        }
        assert client.post(path + "/answer", json=answer).status_code == 200
        assert client.post(path + "/answer", json=answer).status_code == 409
        result(socket, ids, "completed")
    after = before["events"][-1]["sequence"]
    delta = client.get(path + "/timeline", params={"after": after}).raise_for_status().json()
    assert delta["events"] and all(e["sequence"] > after for e in delta["events"])
    assert before["events"] + delta["events"] == client.get(path + "/timeline").json()["events"]
    assert delta["view"] == stream_result(client.get(path + "/events").text)
    with connect(client) as socket:
        # 새 연결은 이전 알림 순번에 기대지 않고 현재 화면부터 읽는다.
        cursor = {"run_id": run_id, "view_id": view_id, "seq": 1}
        _, fresh = snapshot(socket, run_id, "completed", after=cursor)
        assert fresh != view_id
        assert socket.receive()["type"] == "websocket.close"
    assert set(client.app_state["runs"]) == {UUID(run_id)}


def test_watchers_do_not_consume_each_others_notifications_or_cancel(client):
    path, view, _ = start(client)
    run_id = view["run_id"]
    with connect(client) as a, connect(client) as b:
        first, _ = snapshot(a, run_id, "waiting_clarification")
        second, _ = snapshot(b, run_id, "waiting_clarification")
        with connect(client) as c:
            third, _ = snapshot(c, run_id, "waiting_clarification")
            unsubscribe(c, third)
        assert client.get(path).json() == view
        assert client.post(path + "/cancel").status_code == 200
        result(a, first, "cancelled")
        result(b, second, "cancelled")
    assert stream_result(client.get(path + "/events").text)["status"] == "cancelled"


@pytest.mark.parametrize("bad", ["command", "future", "other", "oversized"])
def test_wrong_frames_never_change_run(client, bad):
    path, view, _ = start(client)
    with connect(client) as socket:
        ids, _ = snapshot(socket, view["run_id"], "waiting_clarification")
        if bad == "command":
            socket.send_json(
                {
                    "type": "command",
                    **ids,
                    "expected_revision": 1,
                    "command_id": str(uuid4()),
                    "action": "cancel",
                    "data": {},
                }
            )
        elif bad == "oversized":
            socket.send_text("가" * 1400)
        else:
            if bad == "other":
                ids["sub_id"] = "other"
            socket.send_json({"type": "applied", **ids, "seq": 1 if bad == "future" else 0})
        assert socket.receive_json() == {
            "type": "error",
            "code": "subscription_unavailable",
            "retryable": False,
        }
        assert socket.receive()["type"] == "websocket.close"
    assert client.get(path).json() == view


@pytest.mark.parametrize(
    ("url", "headers", "protocols"),
    [
        (LOCAL, {}, ["hearts.v1"]),
        (LOCAL, {"Origin": "https://other.invalid"}, ["hearts.v1"]),
        (LOCAL, ORIGIN, []),
        (LOCAL, ORIGIN, ["other", "hearts.v1"]),
        (LOCAL + "?q=1", ORIGIN, ["hearts.v1"]),
        ("ws://localhost/api/runs/ws", ORIGIN, ["hearts.v1"]),
    ],
)
def test_reject_before_accept(client, url, headers, protocols):
    with pytest.raises(WebSocketDisconnect), connect(client, url, headers, protocols):
        pytest.fail("허용하지 않는 연결입니다.")


def test_shared_auth_scope_and_connection_limit(proxy):
    with shared_client(proxy) as client:
        for headers in (
            SESSION,
            web() | {"X-API-Key": "unused"},
            web() | {"X-Forwarded-Proto": "http"},
            web() | {"Origin": "https://other.invalid"},
            web() | {"X-Hearts-Proxy-Key": "bad"},
        ):
            with pytest.raises(WebSocketDisconnect), connect(client, SHARED, headers):
                pytest.fail("웹 인증을 통과했습니다.")
        path, view, _ = start(client, "/runs/read", web())
        run_id = view["run_id"]
        assert client.get(path + "/timeline", headers=web("dev2")).status_code == 404
        with ExitStack() as stack:
            watchers = []
            for _ in range(7):
                socket = stack.enter_context(connect(client, SHARED, web()))
                ids, _ = snapshot(socket, run_id, "waiting_clarification")
                watchers.append((socket, ids))
            # 종료 프레임을 받은 뒤에도 ASGI의 finally에서 연결 수를 정리 중일 수 있다.
            # 여덟 번째 세션까지 닫고 나서 남은 일곱 연결과 함께 빈자리 하나를 재사용한다.
            with connect(client, SHARED, web()) as last:
                last_ids, _ = snapshot(last, run_id, "waiting_clarification")
                with pytest.raises(WebSocketDisconnect) as blocked, connect(client, SHARED, web()):
                    pytest.fail("한 소유자의 연결 한도를 넘겼습니다.")
                assert blocked.value.code == 1013
                with connect(client, SHARED, web("dev2")) as socket:
                    _, error = subscribe(socket, run_id)
                    assert error == {
                        "type": "error",
                        "code": "subscription_unavailable",
                        "retryable": False,
                    }
                    assert socket.receive()["type"] == "websocket.close"
                unsubscribe(last, last_ids)
            with connect(client, SHARED, web()) as replacement:
                ids, _ = snapshot(replacement, run_id, "waiting_clarification")
                unsubscribe(replacement, ids)
            for socket, ids in watchers:
                unsubscribe(socket, ids)
        assert client.get(path, headers=web()).json() == view


def test_unapplied_window_pauses_then_sends_latest_and_timeout_only_ends_watch(client, monkeypatch):
    from app.websocket_v1 import playground

    monkeypatch.setattr(playground, "WINDOW", 1)
    path, view, _ = start(client)
    run_id = view["run_id"]
    run = client.app_state["runs"][UUID(run_id)]
    with connect(client) as socket:
        ids, _ = snapshot(socket, run_id, "waiting_clarification")
        client.portal.call(run.changed.set)
        first = socket.receive_json()
        assert first["seq"] == 1 and first["kind"] == "clarification"
        # 첫 알림을 확인하기 전에는 같은 대기 알림이 더 쌓이지 않는다.
        client.portal.call(run.changed.set)
        assert client.post(path + "/cancel").status_code == 200
        socket.send_json({"type": "applied", **ids, "seq": 1})
        last = socket.receive_json()
        assert last["seq"] == 2 and last["kind"] == "result"
        assert last["data"]["status"] == "cancelled"
        socket.send_json({"type": "applied", **ids, "seq": 2})
        assert socket.receive()["type"] == "websocket.close"

    monkeypatch.setattr(playground, "APPLY_TIMEOUT", 0.1)
    path, view, _ = start(client)
    run_id = view["run_id"]
    with connect(client) as socket:
        snapshot(socket, run_id, "waiting_clarification")
        client.portal.call(client.app_state["runs"][UUID(run_id)].changed.set)
        assert socket.receive_json()["seq"] == 1
        assert socket.receive()["type"] == "websocket.close"
    assert client.get(path).json() == view


def test_logout_ends_open_subscription_before_next_event(proxy, engine):
    with shared_client(proxy) as client:
        login(client, issue(client))
        path, view, _ = start(client, headers=SESSION)
        run_id = view["run_id"]
        with connect(client, SHARED, SESSION) as socket:
            snapshot(socket, run_id, "waiting_clarification")
            assert client.get(path + "/timeline").json()["view"] == view
            assert client.post("/logout", headers=SESSION).status_code == 204
            client.portal.call(client.app_state["runs"][UUID(run_id)].changed.set)
            assert socket.receive()["type"] == "websocket.close"
        assert client.get(path + "/timeline").status_code == 401
        with pytest.raises(WebSocketDisconnect), connect(client, SHARED, SESSION):
            pytest.fail("로그아웃된 세션입니다.")
