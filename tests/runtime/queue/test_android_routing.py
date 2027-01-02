"""Android 7a·7b·7c·Gateway 큐 라우팅과 플랫폼 전환 격리 시험."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID
from app.core.developer_keys import digest, keys
from app.playground import scope_for
from app.runtime import queued_turn, runs
from app.runtime.queue.commands import Rejected
from app.websocket_v1.playground import WINDOW

from ..api_helpers import (
    HOST,
    expire_keys,
    issue,
    local_client,
    shared_client,
    stream_result,
    wait_for_run,
)
from ..openai_helpers import call as model_call
from ..openai_helpers import message, response
from ..run_helpers import Bank, script, until, use
from ..test_playground_queue import (
    ANDROID,
    ANDROID_7B,
    ANDROID_7C,
    ANDROID_7C_ALL,
    ANDROID_ALL,
    ANDROID_SOCKET,
    ANDROID_USER,
    QUEUE,
    android_auto,
    android_gateway,
    android_request,
    assert_completed_turns,
    begin,
    has_queue,
    request,
    turns,
)
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from ..test_playground_websocket import connect, result
from ..test_task_progress import lookup, reader


@pytest.mark.parametrize("target", ["", "*", "invalid", str(scope_for("session", "dev1").user_id)])
def test_android_socket_requires_an_explicit_api_owner(
    proxy, engine, monkeypatch, gateway_api, target
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, target)
    with shared_client(proxy) as client:
        headers = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        assert (
            "android_7b" not in client.get("/api/config", headers=headers).raise_for_status().json()
        )
        with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET, headers):
            pytest.fail("지정하지 않은 계정이 연결됐습니다.")


def test_android_socket_rejects_other_accounts_platforms_and_command_negotiation(
    proxy, engine, monkeypatch, gateway_api
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        assert client.get("/api/config", headers=auth).json()["android_7b"] is True
        for headers in (other, key, key | {"X-Hearts-Platform": "ios"}):
            assert (
                "android_7b"
                not in client.get("/api/config", headers=headers).raise_for_status().json()
            )
        for headers in (
            other,
            key,
            ANDROID,
            key | {"X-Hearts-Platform": "ios"},
            auth | {"X-Hearts-Proxy-Key": "invalid"},
            auth | {"Origin": f"https://{HOST}"},
            auth | {"X-Mobile-Token": "invalid"},
            auth | {"Cookie": "unused=1"},
        ):
            with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET, headers):
                pytest.fail("허용되지 않은 Android 구독입니다.")
        with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET + "?q=1", auth):
            pytest.fail("질의 문자열을 허용했습니다.")
        for features in (["playground.commands"], ["playground.commands", "playground.details"]):
            with connect(client, ANDROID_SOCKET, auth) as socket:
                hello = socket.receive_json()
                assert (
                    hello["features"] == ["android.timeline"] and not hello["feature_negotiation"]
                )
                socket.send_json({"type": "client.features", "features": features})
                assert socket.receive_json()["code"] == "subscription_unavailable"
                assert socket.receive()["type"] == "websocket.close"


def expect_android_command_rejection(socket, ids, question):
    # 질문 공개 후 7a 턴 정산이 끝나면 같은 질문 알림이 거절 응답보다 먼저 올 수 있다.
    # applied 전의 미확인 한도 안에서 같은 구독·질문의 순차 알림만 허용한다.
    frame = socket.receive_json()
    for seq in range(1, WINDOW + 1):
        if frame["type"] != "event":
            break
        assert frame == {
            "type": "event",
            **ids,
            "seq": seq,
            "revision": seq + 1,
            "kind": "clarification",
            "data": {
                "question_id": question["question_id"],
                "expires_at": datetime.fromisoformat(question["expires_at"]).isoformat(),
            },
        }
        frame = socket.receive_json()
    assert frame == {"type": "error", "code": "subscription_unavailable", "retryable": False}
    assert socket.receive()["type"] == "websocket.close"


@pytest.mark.runtime_db
def test_android_subscription_only_observes_original_key_and_resumes_same_run(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    sent, replies = gateway_api
    replies.extend(
        [
            response(
                model_call("ask_user", question="어느 요일인가요?", options=[]), model=LUNA_MODEL_ID
            ),
            response(message("정상 운영합니다."), model=LUNA_MODEL_ID),
        ]
    )
    body = android_request()
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        second = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        run_id = start["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth, timeout=10)
        assert waiting["decision_policy"] == "7c" and waiting["llm_gateway"] == "auto"
        for headers in (second, other):
            assert client.get(path + "/timeline", headers=headers).status_code == 404

        def subscribe_app(socket):
            assert socket.accepted_subprotocol == "hearts.v1"
            assert socket.receive_json()["features"] == ["android.timeline"]
            ids = {"run_id": run_id, "sub_id": str(uuid4())}
            socket.send_json({"type": "subscribe", **ids})
            return ids, socket.receive_json()

        with connect(client, ANDROID_SOCKET, second) as socket:
            assert subscribe_app(socket)[1]["code"] == "subscription_unavailable"
        with connect(client, ANDROID_SOCKET, auth) as socket:
            ids, sync = subscribe_app(socket)
            assert sync["view"] == {"status": "waiting_clarification"}
            assert "timeline" not in sync
            # 대기 상태를 다시 알리는 시점과 읽기 전용 연결의 명령 거절을 겹치게 한다.
            client.portal.call(client.app_state["runs"][UUID(run_id)].changed.set)
            socket.send_json(
                {
                    "type": "command",
                    **ids,
                    "command_id": str(uuid4()),
                    "expected_revision": 1,
                    "action": "cancel",
                    "data": {},
                }
            )
            expect_android_command_rejection(socket, ids, waiting["clarification"])
        assert len(sent) == 1
        assert client.get(path, headers=auth).raise_for_status().json() == waiting
        with connect(client, ANDROID_SOCKET, auth) as socket:
            ids, sync = subscribe_app(socket)
            assert sync["type"] == "sync" and ids.items() <= sync.items()
            page = client.get(path + "/timeline?after=0", headers=auth).raise_for_status().json()
            assert page["view"] == waiting and page["through"] > 0
            socket.send_json({"type": "applied", **ids, "seq": 0})
            answer = {"question_id": waiting["clarification"]["question_id"], "text": "화요일"}
            assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
            result(socket, ids, "completed")
        end = client.get(path + "/timeline", params={"after": page["through"]}, headers=auth).json()
        sse = client.get(path + "/events", headers=auth | {"Last-Event-ID": str(page["through"])})
        assert stream_result(sse.text) == end["view"]
        assert end["view"]["run_id"] == run_id and end["view"]["status"] == "completed"
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == run_id
        monkeypatch.setattr("app.websocket_v1.playground.RECHECK", 0.1)
        with connect(client, ANDROID_SOCKET, auth) as socket:
            assert subscribe_app(socket)[1]["view"]["status"] == "completed"
            expire_keys(engine, keys.c.digest == digest(auth["X-API-Key"]))
            assert socket.receive()["type"] == "websocket.close"
        assert client.get(path + "/timeline", headers=auth).status_code == 401
    assert len(sent) == 2
    assert_completed_turns(postgres, body, 2)


@pytest.mark.parametrize(
    "target", [None, "", "*", "not-a-uuid", str(scope_for("session", "dev1").user_id)]
)
def test_android_queue_is_off_unless_the_authenticated_user_matches(
    proxy, engine, monkeypatch, target, gateway_api, budget_path
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    android_gateway(monkeypatch, "auto")
    if target is None:
        monkeypatch.delenv(ANDROID_USER, raising=False)
    else:
        monkeypatch.setenv(ANDROID_USER, target)
    gateway_api[1].append(response(message("월요일은 쉽니다.")))
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        reply = client.post("/api/runs", headers=auth, json=android_request())
        assert reply.status_code == 202 and "runtime" not in reply.json()
        assert "llm_gateway" not in reply.json() and "decision_policy" not in reply.json()
        path = "/api/runs/" + reply.json()["run_id"]
        wait_for_run(client, path, "completed", headers=auth)


@pytest.mark.parametrize("all_users", [False, True])
def test_android_queue_filters_the_client_before_requiring_postgres(
    proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    android_auto(monkeypatch, all_users)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    sent, replies = gateway_api
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        body = android_request()
        assert client.post("/api/runs", headers=ANDROID, json=body).status_code == 401
        assert client.post("/api/runs", headers=auth, json=body).status_code == 503
        # 위치 사용과 지도 표시는 독립적인 선택 필드다. DB가 없으면 직접 실행하지 않는다.
        for options in ({"location": True}, {"location": False, "can_show_map": False}):
            assert client.post("/api/runs", headers=auth, json=body | options).status_code == 503
        assert (
            client.post(
                "/api/runs", headers=auth, json=body | {"files": [str(uuid4())]}
            ).status_code
            == 404
        )
        for field, value in (
            ("runtime", "7a"),
            ("agent_loop", "7c"),
            ("llm_gateway", "luna"),
            ("decision_policy", "7c"),
            ("decision_7c", True),
            ("can_show_map", "true"),
            ("location", 1),
        ):
            assert (
                client.post("/api/runs", headers=auth, json=body | {field: value}).status_code
                == 422
            )
        token = auth | {"X-Mobile-Token": "invalid"}
        assert client.post("/api/runs", headers=token, json=body).status_code == 422
        assert not client.app_state["runs"] and not sent
        for headers, change in (
            (key, {}),
            (key | {"X-Hearts-Platform": "ios"}, {}),
            ([*auth.items(), ("X-Hearts-Platform", "ios")], {}),
            ([*auth.items(), *ANDROID.items()], {}),
            (auth, {"mode": "openai"}),
            (auth, {"request_id": None}),
            (auth, {"voice": False}),
            (auth, {"can_show_map": True, "mode": "openai"}),
            (auth, {"can_show_map": True, "location": True, "voice": False}),
            (key | {"X-Hearts-Platform": "ios"}, {"can_show_map": True}),
        ):
            replies.append(response(message("정상 응답")))
            reply = client.post("/api/runs", headers=headers, json=android_request(**change))
            assert reply.status_code == 202 and "runtime" not in reply.json()
            assert "llm_gateway" not in reply.json()
            assert "decision_policy" not in reply.json()
            path = "/api/runs/" + reply.json()["run_id"]
            wait_for_run(client, path, "completed", headers=key)


@pytest.mark.parametrize("flag", ["0", "true", "*"])
def test_android_all_requires_explicit_opt_in(
    proxy, engine, monkeypatch, gateway_api, budget_path, flag
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv(ANDROID_ALL, flag)
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "auto")
    gateway_api[1].append(response(message("정상 응답")))
    with shared_client(proxy) as client:
        target = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        assert client.post("/api/runs", headers=target, json=android_request()).status_code == 503
        reply = client.post("/api/runs", headers=other, json=android_request())
        assert reply.status_code == 202
        assert "runtime" not in reply.json() and "llm_gateway" not in reply.json()
        wait_for_run(client, "/api/runs/" + reply.json()["run_id"], "completed", headers=other)


@pytest.mark.runtime_db
@pytest.mark.parametrize("location", [False, True])
def test_android_map_chat_keeps_queue_and_location_permission(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, location
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    monkeypatch.setenv("KAKAO_REST_API_KEY", "offline-test")
    sent, replies = gateway_api
    answer = "지도에 표시했습니다." if location else "현재 위치 사용을 허용해 주세요."
    replies.extend(
        [
            response(model_call("show_current_location"), model=LUNA_MODEL_ID),
            response(message(answer), model=LUNA_MODEL_ID),
        ]
    )
    body = android_request(message="지금 내 위치를 지도에 보여 줘", can_show_map=True)
    if location:
        body["location"] = True
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert start.get("runtime") == "7a" and start.get("decision_policy") == "7c"
        path = "/api/runs/" + start["run_id"]
        if location:
            run = client.app_state["runs"][UUID(start["run_id"])]
            client.portal.call(until, lambda: run.location_request)
            timeline = client.get(path + "/timeline", headers=auth).raise_for_status().json()
            request_id = timeline["view"]["location_request"]["request_id"]
            point = {"request_id": request_id, "latitude": 37.123456, "longitude": 127.654321}
            assert client.post(path + "/location", headers=auth, json=point).status_code == 204
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        events = client.get(path + "/events", headers=auth).text
        retry = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        for view in (final, stream_result(events), retry):
            assert view["run_id"] == start["run_id"]
            assert view["runtime"] == "7a" and view["decision_policy"] == "7c"
            assert view["llm_gateway"] == "auto" and "agent_loop" not in view
            assert ("nearby_map" in view) == location
        assert events.count("event: location_request\n") == int(location)
        assert final["summary"]["tool_calls"] == 1 and len(sent) == 2
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("all_decisions", "options"),
    [(False, {}), (True, {}), (False, {"can_show_map": True})],
)
def test_android_7c_read_decisions_follow_owner_or_all_users(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, run_logs, all_decisions, options
):
    android_auto(monkeypatch, True)
    if all_decisions:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([reader(lookup)], []))
    sent, replies = gateway_api
    body = android_request(**options)
    with shared_client(proxy) as client:
        for owner in ("dev1", "dev2"):
            enabled = all_decisions or owner == "dev1"
            expected = 1 if enabled else 2
            headers = ANDROID | {"X-API-Key": issue(client, owner)["api_key"]}
            for i in (1, 2):
                item = model_call("lookup") | {"call_id": f"call_{i}", "id": f"fc_{i}"}
                replies.append(response(item, model=LUNA_MODEL_ID))
            final_model = LUNA_MODEL_ID if expected == 1 else OPENAI_MODEL_ID
            replies.append(response(message("확인했습니다."), model=final_model))
            start = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            path = "/api/runs/" + start["run_id"]
            final = wait_for_run(client, path, "completed", headers=headers, timeout=10)
            retry = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            for view in (
                start,
                final,
                retry,
                stream_result(client.get(path + "/events", headers=headers).text),
            ):
                assert view["run_id"] == start["run_id"]
                assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
                assert "agent_loop" not in view
                assert view.get("decision_policy") == ("7c" if enabled else None)
            assert final["summary"]["tool_calls"] == expected
            decisions = [
                r["status"]
                for r in run_logs()
                if r["run_id"] == start["run_id"] and r["stage"] == "decision_7c"
            ]
            assert decisions == (["completed", "stopped"] if enabled else [])
    assert len(sent) == 6
    rows = turns(postgres)
    assert len(rows) == 2 and len({r["owner_id"] for r in rows}) == 2
    assert all(r["settled"] and r["released"] and r["outcome"] == "succeeded" for r in rows)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("queue_all", "decision_flag", "owner"),
    [
        (True, "0", ""),
        (True, "true", ""),
        (True, " 1", ""),
        (True, "*", ""),
        (False, "1", ""),
        (True, "0", "*"),
        (True, "0", "invalid"),
        (True, "0", str(scope_for("session", "dev1").user_id)),
    ],
)
def test_7c_invalid_selector_cannot_broaden_scope(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, queue_all, decision_flag, owner
):
    android_auto(monkeypatch, queue_all)
    monkeypatch.setenv(ANDROID_7C_ALL, decision_flag)
    monkeypatch.setenv(ANDROID_7C, owner)
    gateway_api[1].append(response(message("기존 답변"), model=LUNA_MODEL_ID))
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        final = wait_for_run(
            client, "/api/runs/" + start["run_id"], "completed", headers=auth, timeout=10
        )
        assert final["runtime"] == "7a" and final["llm_gateway"] == "auto"
        assert "decision_policy" not in start and "decision_policy" not in final


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_decisions", [False, True])
def test_android_all_routes_both_owners_and_keeps_same_request_id_separate(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_decisions
):
    monkeypatch.setenv(ANDROID_ALL, "1")
    if all_decisions:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    # 기존 한 계정의 고정 정책이 전체 적용에 섞이지 않아야 한다.
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "terra")
    sent, replies = gateway_api
    expected = {}
    body = android_request()
    with shared_client(proxy) as client:
        first = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        second = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        for user, auth, other, prompt, role, model in (
            ("dev1", first, second, "오늘 저녁 메뉴 추천해 줘", "chat", LUNA_MODEL_ID),
            ("dev2", second, first, "두 메뉴의 장단점을 심층 분석해 줘", "reason", OPENAI_MODEL_ID),
        ):
            replies.append(response(message("답변입니다."), model=model))
            request_body = body | {"message": prompt}
            start = client.post("/api/runs", headers=auth, json=request_body)
            assert start.status_code == 202
            run_id = start.json()["run_id"]
            path = "/api/runs/" + run_id
            final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
            for view in (start.json(), final):
                assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
                if all_decisions:
                    assert view["decision_policy"] == "7c"
                else:
                    assert "decision_policy" not in view
            roles = final["summary"]["bedrock"]["roles"]
            assert [(r["role"], r["model_id"]) for r in roles] == [(role, model)]
            assert client.get(path, headers=other).status_code == 404
            assert client.get(path + "/events", headers=other).status_code == 404
            assert client.post(path + "/cancel", headers=other).status_code == 404
            retry = client.post("/api/runs", headers=auth, json=request_body)
            assert retry.json()["run_id"] == run_id
            expected[UUID(run_id)] = str(scope_for("api", user).user_id)
        for auth in (first, second):
            assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID, OPENAI_MODEL_ID]
    rows = turns(postgres)
    assert len(rows) == len(expected) == 2
    assert {r["result_id"] for r in rows} == expected.keys()
    for row in rows:
        assert row["owner_id"] == row["worker_user_id"] == expected[row["result_id"]]
        assert row["handler"] == "playground.turn@1" and row["outcome"] == "succeeded"
        assert row["entry_id"] and row["settled"] and row["released"]


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("initial", "later", "options"),
    [
        ("", None, {}),
        ("luna", None, {}),
        ("", "luna", {}),
        ("luna", "", {}),
        ("luna", "terra", {}),
        ("", "auto", {}),
        # 앞 대화가 만료돼도 지도 옵션과 이전 실행 ID는 원래 턴에서 복원한다.
        pytest.param(
            "luna",
            "auto",
            {"previous_run_id": str(UUID(int=1)), "can_show_map": True, "location": True},
            id="map-follow-up",
        ),
    ],
)
def test_android_queue_reuses_the_original_run_and_sse_after_config_change(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, initial, later, options
):
    sent, replies = gateway_api
    android_gateway(monkeypatch, initial)
    if initial == "luna":
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    policy = "7c" if initial == "luna" else None
    model = LUNA_MODEL_ID if initial == "luna" else OPENAI_MODEL_ID
    replies.extend(
        [
            response(model_call("ask_user", question="어느 요일인가요?", options=[]), model=model),
            response(message("화요일은 정상 운영합니다."), model=model),
        ]
    )
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    body = android_request(**options)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        reply = client.post("/api/runs", headers=auth, json=body)
        assert reply.status_code == 202 and reply.json()["runtime"] == "7a"
        run_id = reply.json()["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth, timeout=10)
        assert waiting.get("llm_gateway") == (initial or None)
        assert waiting.get("decision_policy") == policy
        assert client.get(path, headers=other).status_code == 404
        assert client.post(path + "/cancel", headers=other).status_code == 404
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == run_id
        changed = body | {"previous_run_id": str(uuid4())}
        assert client.post("/api/runs", headers=auth, json=changed).status_code == 409
    assert_completed_turns(postgres, body, 1)
    assert len(sent) == 1

    if later == "auto":
        monkeypatch.setenv(ANDROID_ALL, "1")
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    else:
        monkeypatch.setenv(ANDROID_7C, "" if policy else str(scope_for("api", "dev1").user_id))
    if later is None:
        monkeypatch.delenv(ANDROID_USER)
    else:
        android_gateway(monkeypatch, later)
    with shared_client(proxy) as client:
        with monkeypatch.context() as patch:
            patch.delenv("OPENAI_API_KEY")
            resumed = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert resumed["run_id"] == run_id and resumed["runtime"] == "7a"
        assert resumed.get("llm_gateway") == (initial or None)
        assert resumed.get("decision_policy") == policy
        assert resumed["clarification"] == waiting["clarification"]
        restored = client.app_state["runs"][UUID(run_id)]
        assert restored.can_show_map == body.get("can_show_map", False)
        assert restored.location == body.get("location", False)
        assert client.post("/api/runs", headers=auth, json=changed).status_code == 409
        answer = {"question_id": waiting["clarification"]["question_id"], "text": "화요일"}
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 409
        final = stream_result(client.get(path + "/events", headers=auth).text)
        assert final["run_id"] == run_id and final["runtime"] == "7a"
        assert final.get("llm_gateway") == (initial or None)
        assert final.get("decision_policy") == policy
        assert final["status"] == "completed" and final["message"] == "화요일은 정상 운영합니다."
        if later is None:
            replies.append(response(message("새 일반 채팅")))
            regular = client.post("/api/runs", headers=auth, json=android_request()).json()
            assert "runtime" not in regular and "llm_gateway" not in regular
            wait_for_run(client, "/api/runs/" + regular["run_id"], "completed", headers=auth)
    assert [r["model"] for r in sent] == [model, model] + (
        [OPENAI_MODEL_ID] if later is None else []
    )
    assert_completed_turns(postgres, body, 2)
    assert all(row["result_id"] == UUID(run_id) for row in turns(postgres))


@pytest.mark.runtime_db
def test_android_rollback_keeps_both_original_waits_and_routes_new_requests(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    replies.extend(
        [
            response(model_call("ask_user", question="어느 요일인가요?", options=[])),
            response(model_call("pay", amount=3)),
            response(message("화요일입니다.")),
            response(message("처리 완료")),
            response(message("새 요청")),
        ]
    )
    original, queued = android_request(), android_request(message="가상 이체")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        first = client.post("/api/runs", headers=auth, json=original).raise_for_status().json()
        first_path = "/api/runs/" + first["run_id"]
        question = wait_for_run(client, first_path, "waiting_clarification", headers=auth)
        assert "runtime" not in question

    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        second = client.post("/api/runs", headers=auth, json=queued).raise_for_status().json()
        second_path = "/api/runs/" + second["run_id"]
        approval = wait_for_run(client, second_path, "waiting_approval", headers=auth, timeout=10)
        assert approval["runtime"] == "7a" and not bank.sent

    monkeypatch.delenv(ANDROID_USER)
    with shared_client(proxy) as client:
        for body, waiting, field in (
            (original, question, "clarification"),
            (queued, approval, "approval"),
        ):
            retry = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
            assert retry["run_id"] == waiting["run_id"] and retry[field] == waiting[field]
            assert retry.get("runtime") == waiting.get("runtime")
        answer = {"question_id": question["clarification"]["question_id"], "text": "화요일"}
        assert client.post(first_path + "/answer", headers=auth, json=answer).status_code == 200
        assert "runtime" not in wait_for_run(client, first_path, "completed", headers=auth)
        decision = {"approval_id": approval["approval"]["approval_id"], "approve": True}
        assert (
            client.post(second_path + "/decision", headers=auth, json=decision).status_code == 200
        )
        final = wait_for_run(client, second_path, "completed", headers=auth, timeout=10)
        assert final["runtime"] == "7a" and len(bank.sent) == 1
        new = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        assert "runtime" not in new
        wait_for_run(client, "/api/runs/" + new["run_id"], "completed", headers=auth)
    assert len(sent) == 5 and len(bank.sent) == 1
    assert_completed_turns(postgres, queued, 2)
    assert {row["result_id"] for row in turns(postgres)} == {UUID(second["run_id"])}


@pytest.mark.runtime_db
def test_enabling_android_queue_does_not_move_a_restored_direct_followup(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    replies.extend(
        [
            response(message("평일에 이용할 수 있습니다.")),
            response(model_call("ask_user", question="어느 요일인가요?", options=[])),
            response(message("월요일에 방문하세요.")),
        ]
    )
    monkeypatch.delenv(ANDROID_USER, raising=False)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        first = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=auth)
        body = android_request(message="언제 갈까요?", previous_run_id=first["run_id"])
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth)
        assert "runtime" not in waiting

    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "luna")
    with shared_client(proxy) as client:
        retry = client.post("/api/runs", headers=auth, json=body)
        assert retry.status_code == 202 and retry.json()["run_id"] == start["run_id"]
        assert (
            "runtime" not in retry.json()
            and "llm_gateway" not in retry.json()
            and retry.json()["clarification"] == waiting["clarification"]
        )
        answer = {"question_id": waiting["clarification"]["question_id"], "text": "월요일"}
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
        final = wait_for_run(client, path, "completed", headers=auth)
        assert final["message"] == "월요일에 방문하세요." and "runtime" not in final
    assert len(sent) == 3
    assert not has_queue(postgres) or not turns(postgres)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("policy", "owner", "expected", "model"),
    [
        ("", "dev1", None, OPENAI_MODEL_ID),
        ("auto", "dev2", None, OPENAI_MODEL_ID),
        ("hybrid", "dev1", None, OPENAI_MODEL_ID),
        ("auto", "dev1", "auto", LUNA_MODEL_ID),
        ("luna", "dev1", "luna", LUNA_MODEL_ID),
        ("terra", "dev1", "terra", OPENAI_MODEL_ID),
    ],
)
def test_android_queue_preserves_context_model_and_usage_when_changing_platform(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, policy, owner, expected, model
):
    sent, replies = gateway_api
    android_gateway(monkeypatch, policy, owner)
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    replies.extend(
        [
            response(message("가상 도서관은 월요일에 쉽니다.")),
            response(message("화요일입니다."), model=model),
        ]
    )
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        first = (
            client.post("/api/runs", headers=key, json=android_request()).raise_for_status().json()
        )
        assert "runtime" not in first and "llm_gateway" not in first
        detail = wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=key)
        assert "decision_policy" not in first
        body = android_request(message="다음 날은요?", previous_run_id=first["run_id"])

        async def full(*args, **kwargs):
            raise Rejected(503, "QUEUE_FULL")

        with monkeypatch.context() as patch:
            patch.setattr(queued_turn, "capacity", full)
            assert client.post("/api/runs", headers=auth, json=body).status_code == 429
            assert len(sent) == 1 and not turns(postgres)
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert start["runtime"] == "7a" and start.get("llm_gateway") == expected
        assert start["decision_policy"] == "7c"
        path = "/api/runs/" + start["run_id"]
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        assert final["runtime"] == "7a" and "agent_loop" not in final
        assert final.get("llm_gateway") == expected
        assert final["decision_policy"] == "7c"
        if expected is None:
            assert "llm_gateway" not in final
        role = "chat" if expected == "auto" else "agent"
        usage = final["summary"]["bedrock"]
        assert [(r["role"], r["model_id"]) for r in usage["roles"]] == [(role, model)]
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == final["run_id"]
        assert client.post("/api/runs", headers=key, json=body).status_code == 409
        another_key = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        assert client.post("/api/runs", headers=another_key, json=body).status_code == 409
        assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 2
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, model]
    assert detail["message"] in json.dumps(sent[1]["input"], ensure_ascii=False)
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_users", [False, True])
def test_android_auto_matches_server_default_and_concurrent_retry_only_runs_once(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    if all_users:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    else:
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    android_auto(monkeypatch, all_users)
    sent, replies = gateway_api
    replies.append(response(message("정상 응답"), model=LUNA_MODEL_ID))
    body = android_request()
    # 두 접수가 모두 최초 중복 검사를 지난 뒤 같은 요청을 한 번만 등록해야 한다.
    prepared = asyncio.Barrier(2)
    prepare = queued_turn.TurnQueue.prepare

    async def prepare_together(queue, scope):
        await prepare(queue, scope)
        await asyncio.wait_for(prepared.wait(), timeout=10)

    monkeypatch.setattr(queued_turn.TurnQueue, "prepare", prepare_together)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        with ThreadPoolExecutor(2) as pool:
            submissions = [
                pool.submit(client.post, "/api/runs", headers=auth, json=body) for _ in range(2)
            ]
            first, retry = [job.result().raise_for_status().json() for job in submissions]
        assert first["run_id"] == retry["run_id"]
        for view in (first, retry):
            assert view["decision_policy"] == "7c"
            assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
        wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=auth, timeout=10)
        assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_android_auto_requires_valid_settings_and_routes_reasoning_only_for_target(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "auto")
    body = android_request(message="두 정책의 장단점을 심층 분석해 줘")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        with monkeypatch.context() as patch:
            patch.setenv("HEARTS_LLM_MODELS", '{"reason":"luna"}')
            assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        with monkeypatch.context() as patch:
            patch.delenv("OPENAI_API_KEY")
            assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        assert not sent and not client.app_state["runs"] and not turns(postgres)
        for headers, model, role in [
            (auth, OPENAI_MODEL_ID, "reason"),
            (other, LUNA_MODEL_ID, "agent"),
        ]:
            replies.append(response(message("분석 결과"), model=model))
            view = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            assert view.get("runtime") == ("7a" if headers == auth else None)
            assert view.get("llm_gateway") == ("auto" if headers == auth else None)
            path = "/api/runs/" + view["run_id"]
            result = wait_for_run(client, path, "completed", headers=headers, timeout=10)
            assert result["summary"]["bedrock"]["roles"][0]["role"] == role
            assert client.get("/api/runs/usage", headers=headers).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("action", "all_users", "decision_scope"),
    [
        ("cancel", False, None),
        ("decline", False, None),
        ("decline", True, None),
        ("cancel", True, "single"),
        ("decline", True, "single"),
        ("cancel", True, "all"),
        ("decline", True, "all"),
        ("approve", True, "all"),
    ],
)
def test_android_auto_only_runs_the_tool_once_on_owner_approval_after_restart(
    postgres,
    proxy,
    engine,
    monkeypatch,
    gateway_api,
    budget_path,
    action,
    all_users,
    decision_scope,
):
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    if decision_scope == "all":
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    elif decision_scope == "single":
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    android_auto(monkeypatch, all_users)
    sent, replies = gateway_api
    replies.append(response(model_call("pay", amount=3), model=LUNA_MODEL_ID))
    body = android_request(message="가상 이체")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=auth, timeout=10)
        assert waiting["runtime"] == "7a" and waiting["llm_gateway"] == "auto"
        assert waiting.get("decision_policy") == ("7c" if decision_scope else None)
        assert not bank.sent
    monkeypatch.delenv(ANDROID_7C, raising=False)
    monkeypatch.delenv(ANDROID_7C_ALL, raising=False)
    monkeypatch.setenv(ANDROID_ALL, "0")
    android_gateway(monkeypatch, "")
    cancel = action == "cancel"
    approve = action == "approve"
    with shared_client(proxy) as client:
        if cancel:
            assert client.post(path + "/cancel", headers=auth).status_code == 200
        else:
            decision = {"approval_id": waiting["approval"]["approval_id"], "approve": approve}
            if approve:
                other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
                assert (
                    client.post(path + "/decision", headers=other, json=decision).status_code == 404
                )
                assert not bank.sent
            replies.append(response(message("처리 완료" if approve else "요청을 거절했습니다.")))
            assert client.post(path + "/decision", headers=auth, json=decision).status_code == 200
            assert client.post(path + "/decision", headers=auth, json=decision).status_code == 409
        status = "cancelled" if cancel else "completed"
        result = wait_for_run(client, path, status, headers=auth, timeout=10)
        assert result["runtime"] == "7a" and result["llm_gateway"] == "auto"
        assert result.get("decision_policy") == ("7c" if decision_scope else None)
    assert len(bank.sent) == (1 if approve else 0)
    assert len(sent) == (1 if cancel else 2)
    assert_completed_turns(postgres, body, 1 if cancel else 2)


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_users", [False, True])
def test_android_gateway_leaves_bedrock_on_7a(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
    android_auto(monkeypatch, all_users)
    if all_users:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.delenv("OPENAI_API_KEY")
    use(monkeypatch, script("기존 모델"))
    body = android_request()
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        assert final["mode"] == "bedrock" and final["runtime"] == "7a"
        assert final.get("decision_policy") == ("7c" if all_users else None)
        assert "llm_gateway" not in final and not gateway_api[0]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_queue_continues_a_regular_conversation_with_the_chosen_gateway(postgres, gateway_api):
    sent, replies = gateway_api
    replies.append(response(message("가상 도서관은 월요일에 쉬어요."), model=OPENAI_MODEL_ID))
    replies.append(response(message("화요일에 방문하세요."), model=LUNA_MODEL_ID))
    with local_client() as client:
        regular = {"message": "가상 도서관 휴관일은?", "mode": "openai", "request_id": str(uuid4())}
        start = client.post("/runs", json=regular).raise_for_status().json()
        first = wait_for_run(client, "/runs/" + start["run_id"], "completed", timeout=10)
        assert "runtime" not in first
        body = request(
            "그럼 언제 갈까요?", mode="openai", llm_gateway="luna", previous_run_id=first["run_id"]
        )
        final = wait_for_run(client, begin(client, body), "completed", timeout=10)
        assert final["llm_gateway"] == "luna" and final["runtime"] == "7a"
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, LUNA_MODEL_ID]
    assert first["message"] in json.dumps(sent[1]["input"], ensure_ascii=False)
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_queue_keeps_7c_hybrid_model_and_usage(postgres, gateway_api, budget_path):
    sent, replies = gateway_api
    body = request(mode="openai", agent_loop="7c", llm_gateway="hybrid")
    part = {"text": body["message"], "choices": ["월요일 일정"], "remainder": "none"}
    plan = model_call("ReadPlan", parts=[part], review={"code": "none", "targets": []})
    replies.append(response(plan, model=LUNA_MODEL_ID))
    with local_client() as client:
        path = begin(client, body)
        final = wait_for_run(client, path, "completed", timeout=10)
        assert final["llm_gateway"] == "hybrid" and final["runtime"] == "7a"
        assert "면접" in final["message"] and final["summary"]["bedrock"]["total_requests"] == 1
        assert begin(client, body) == path
        assert client.post(QUEUE, json=body | {"llm_gateway": "luna"}).status_code == 409
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)
