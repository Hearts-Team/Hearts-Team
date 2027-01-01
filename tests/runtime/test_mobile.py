"""공용 앱 API의 실제 인증·실행 루프를 가상 데이터로 확인한다."""

import asyncio
import base64
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import OPENAI_MODEL_ID, ModelRole
from app.interaction import mobile_use
from app.runtime import mobile

from .api_helpers import issue, shared_client, web
from .openai_helpers import call, response


@pytest.fixture
def fixture():
    scene = json.loads((Path(__file__).parents[2] / "examples/mobile-use.json").read_text())
    return scene


@pytest.fixture
def api_client(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_IPHONE_USE", "1")
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        yield client, key, key | {"X-Mobile-Token": str(uuid4())}


def test_iphone_without_negotiation_cannot_route_or_run(proxy, engine, fixture, api, monkeypatch):
    monkeypatch.delenv("HEARTS_IPHONE_USE", raising=False)
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        ios = key | {"X-Hearts-Platform": "ios"}
        android = key | {"User-Agent": "okhttp/4.12.0"}
        for hdr in (
            ios,
            ios | {"X-Hearts-Mobile-Use": "2"},
            key | {"X-Hearts-Mobile-Use": "1"},
            key | {"User-Agent": "Iris/23 CFNetwork Darwin"},
            key,
        ):
            assert client.get("/api/config", headers=hdr).json().get("mobile_use") is None
            response = client.post(
                "/api/runs/mobile-route", headers=hdr, json={"message": "가상 앱에서 찾기"}
            )
            assert response.status_code == 404
        support = client.get("/api/config", headers=android).json()["mobile_use"]
        assert support["routing"] and not support.get("vision")
        fixture["start"]["mobile"]["platform"] = "ios"
        for hdr in (ios, android, key):
            headers = hdr | {"X-Mobile-Token": str(uuid4())}
            r = client.post("/api/runs", headers=headers, json=fixture["start"])
            assert r.status_code == 404
        assert not api[0]


def test_iphone_negotiation_is_native_and_text_only(api_client, fixture, monkeypatch, api):
    monkeypatch.delenv("HEARTS_IPHONE_USE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    client, key, token = api_client
    flags = {"X-Hearts-Platform": "ios", "X-Hearts-Mobile-Use": "1"}
    headers = token | flags
    assert client.get("/api/config", headers=flags).status_code == 401
    config = client.get("/api/config", headers=key | flags).json()["mobile_use"]
    assert config["version"] == 1 and config["routing"] and not config.get("vision")
    duplicate = list((key | flags).items()) + [("X-Hearts-Mobile-Use", "1")]
    assert not client.get("/api/config", headers=duplicate).json().get("mobile_use")
    offer = fixture["start"]["mobile"]
    for platform, app, vision in (
        ("android", "org.example.shop", False),
        ("ios", "web:shop.example", False),
        ("ios", "org.example.shop", True),
    ):
        offer.update(platform=platform, allowed_apps=[app], vision=vision)
        assert client.post("/api/runs", headers=headers, json=fixture["start"]).status_code == 404
    offer["vision"] = False
    r = client.post("/api/runs", headers=key | flags, json=fixture["start"])
    assert r.status_code == 401
    path = start(client, headers, fixture)
    turn = fixture["first"]
    turn["screen"]["app_key"] = app
    for bad in (
        token,
        token | {"X-Hearts-Platform": "ios"},
        token | {"X-Hearts-Platform": "android"},
    ):
        assert client.post(path + "/mobile", headers=bad, json=turn).status_code == 404
    assert not api[0]


def start(client, headers, fixture):
    r = client.post("/api/runs", json=fixture["start"], headers=headers)
    assert r.status_code == 202, r.text
    view = r.json()
    assert view["status"] == "running" and view["mobile"] == fixture["accepted"]["mobile"]
    return "/api/runs/" + view["run_id"]


def test_gate_and_scope(api_client, fixture):
    client, key, headers = api_client
    paths = client.get("/_hearts/openapi.json").json()["paths"]
    for name in ("mobile", "steer"):
        op = paths["/api/runs/{run_id}/" + name]["post"]
        assert any(p["name"] == "X-Mobile-Token" and p["required"] for p in op["parameters"])
    assert "mobile_use" not in client.get("/config", headers=web()).json()
    assert client.post("/runs", headers=web(), json=fixture["start"]).status_code == 404
    assert (
        client.get("/api/config", headers=key).json()["mobile_use"]
        == fixture["config"]["mobile_use"]
    )
    assert client.post("/api/runs", headers=key, json=fixture["start"]).status_code == 401
    bad = client.post("/api/runs", headers=headers, json=fixture["start"] | {"mode": "mock"})
    assert bad.status_code == 422
    path = start(client, headers, fixture)
    assert start(client, headers, fixture) == path
    other = headers | {"X-Mobile-Token": str(uuid4())}
    for bad, extra in (
        (headers, {"message": "다시"}),
        (other, {}),
        (headers, {"request_id": str(uuid4())}),
    ):
        assert (
            client.post("/api/runs", headers=bad, json=fixture["start"] | extra).status_code == 409
        )
    rotated = headers | {"X-API-Key": issue(client)["api_key"]}
    duplicate_token = [*headers.items(), ("X-Mobile-Token", headers["X-Mobile-Token"])]
    for wrong in (
        key,
        other,
        rotated,
        duplicate_token,
        headers | {"X-API-Key": issue(client, "dev2")["api_key"]},
    ):
        assert client.get(path, headers=wrong).status_code == 404
        assert (
            client.post(path + "/mobile", headers=wrong, json=fixture["first"]).status_code == 404
        )
        assert client.post(path + "/cancel", headers=wrong, json={}).status_code == 404
        assert client.post(path + "/steer", headers=wrong, json=fixture["pause"]).status_code == 404
    assert client.get(path + "/events", headers=headers).status_code == 404
    for endpoint in ("/answer", "/decision"):
        assert client.post(path + endpoint, headers=headers, json={}).status_code == 404
    for _ in range(2):
        assert (
            client.post(path + "/cancel", headers=headers, json={}).json()["status"] == "cancelled"
        )
    assert client.post(path + "/mobile", headers=headers, json=fixture["first"]).status_code == 409
    assert (
        "mobile"
        not in client.post(
            "/api/runs", headers=key, json={"message": "안녕", "mode": "mock"}
        ).json()
    )


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_new_goal_and_screen(api_client, fixture, platform, api, monkeypatch, run_logs):
    client, key, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"tool_select":"luna","browser_plan":"openai"}')
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    target = fixture["after"]["screen"]["elements"][0]
    for op, item, message in [
        ("tap", "1", ""),
        ("tap", "2", ""),
        ("done", target["id"], target["label"]),
    ]:
        replies.append(
            response(
                call(
                    "Choice",
                    goal_status="met" if op == "done" else "pending",
                    op=op,
                    target=item,
                    text="",
                    direction="",
                    message=message,
                )
            )
        )
    fixture["start"]["mobile"]["platform"] = platform
    path = start(client, headers, fixture)

    def post(endpoint, data, status=200):
        r = client.post(path + "/" + endpoint, headers=headers, json=data)
        assert r.status_code == status, r.text
        return r.json()

    first = fixture["first"]
    first["screen"]["elements"][1]["actions"] = []
    old = post("mobile", first)
    assert old["target"] == "1" and old["screen_rev"] == 3000000042
    for _ in range(2):
        assert post("steer", fixture["pause"]) == fixture["paused"]
    post("steer", fixture["pause"] | {"kind": "resume"}, 409)
    post("mobile", first, 409)
    assert client.get(path, headers=headers).json()["mobile"]["intent_rev"] == 2
    assert post("steer", fixture["update"]) == fixture["awaiting"]
    # 새 실행의 모델 설정을 바꿔도 기존 세션의 재개와 재접수는 원래 선택을 쓴다.
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"mobile_plan":"luna"}')
    replay = client.post("/api/runs", json=fixture["start"], headers=headers).raise_for_status()
    assert replay.json()["mobile"]["intent_rev"] == 2
    post("mobile", fixture["poll"], 409)
    fresh = fixture["fresh"]
    fresh["previous"]["command_id"] = old["command_id"]
    selected = post("mobile", fresh)
    assert selected["target"] == "2" and selected["intent_rev"] == 2
    assert selected["command_id"] != old["command_id"]
    post("mobile", fresh, 409)
    post("mobile", fixture["after"], 409)
    # 잘못된 명령 ID와 중복 요청은 현재 대기를 닫지 않는다.
    ongoing = [e for e in run_logs() if e["stage"] == "device_response_wait"]
    assert ongoing[-1]["status"] == "started"
    fixture["after"]["previous"]["command_id"] = selected["command_id"]
    assert post("mobile", fixture["after"])["kind"] == "done"
    result = client.get(path, headers=headers).json()
    assert result["status"] == "completed" and result["message"] == target["label"]
    assert result["mobile"]["intent_rev"] == 2
    assert len(sent) == 3 and "7천 원 이하만" in json.dumps(sent[1], ensure_ascii=False)
    assert [request["model"] for request in sent] == [OPENAI_MODEL_ID] * 3
    usage = result["summary"]["bedrock"]
    (role,) = usage["roles"]
    assert role["role"] == "mobile_plan" and role["model_id"] == OPENAI_MODEL_ID
    assert role["requests"] == usage["total_requests"] == 3 and not role["retries"]
    assert role["estimated_cost_usd"] == usage["estimated_cost_usd"] > 0
    assert "7500원" not in str(result) and old["command_id"] not in str(result)
    assert client.get(path, headers=key).status_code == 404
    post("mobile", fixture["after"], 409)

    waits = [e for e in run_logs() if e["stage"] == "device_response_wait"]
    # 첫 화면, 첫 명령(일시 정지), 재개 화면, 다음 명령에 대한 응답.
    assert [e["status"] for e in waits] == [
        "started",
        "completed",
        "started",
        "stopped",
        "started",
        "completed",
        "started",
        "completed",
    ]
    assert len({e["call_id"] for e in waits}) == 4
    for begin, end in zip(waits[::2], waits[1::2], strict=True):
        assert begin["call_id"] == end["call_id"] and end["duration_ms"] >= 0
    assert old["command_id"] not in str(waits) and selected["command_id"] not in str(waits)


def test_invalid_screen_and_private_data(api_client, fixture, caplog):
    client, _, headers = api_client
    path = start(client, headers, fixture) + "/mobile"
    turn = fixture["first"]

    def send(body):
        return client.post(path, json=body, headers=headers)

    assert send(dict(turn, session_id=str(uuid4()))).status_code == 404
    assert (
        send(dict(turn, screen=dict(turn["screen"], app_key="web:other.example"))).status_code
        == 409
    )
    assert send(dict(turn, padding="a" * 50000)).status_code == 413
    marker = "private-fixture-01234567890"
    bad = send(dict(turn, raw=marker))
    assert bad.status_code == 422 and marker not in bad.text
    turn["screen"]["elements"][0]["label"] = marker
    result = send(turn)
    assert result.json()["kind"] == "handoff" and marker not in result.text
    assert marker not in caplog.text and headers["X-Mobile-Token"] not in caplog.text


def test_pause_during_model_and_poll(api_client, fixture, monkeypatch, run_logs):
    client, _, headers = api_client
    fixture["start"]["mode"] = "openai"
    calls = []

    async def plan(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                return mobile_use.Choice(op="tap", target="1", text="", direction="", message="")
        await asyncio.sleep(0.06)
        return mobile_use.Choice(op="tap", target="2", text="", direction="", message="")

    monkeypatch.setattr(mobile_use.gateway, "structured", plan)
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 0.01)
    path = start(client, headers, fixture)

    def post(endpoint, data):
        return (
            client.post(path + "/" + endpoint, headers=headers, json=data).raise_for_status().json()
        )

    assert post("mobile", fixture["first"])["kind"] == "wait"
    assert post("steer", fixture["pause"])["intent_rev"] == 2
    assert post("steer", fixture["update"])["phase"] == "awaiting_screen"
    fixture["fresh"].pop("previous")
    result = post("mobile", fixture["fresh"])
    for turn in range(3, 25):
        if result["kind"] != "wait":
            break
        result = post("mobile", dict(fixture["poll"], turn_id=turn))
    assert result["target"] == "2" and len(calls) == 2
    assert calls[1]["role"] == ModelRole.MOBILE_PLAN
    assert calls[1]["context"].quota_subject is not None
    assert "7천 원 이하만" in calls[1]["messages"][1].content
    assert headers["X-Mobile-Token"] not in str(calls)
    assert post("cancel", {})["status"] == "cancelled"
    # 추론 중 일시 정지와 poll은 기기 대기를 만들지 않는다.
    assert [e["status"] for e in run_logs() if e["stage"] == "device_response_wait"] == [
        "started",
        "completed",
        "started",
        "completed",
        "started",
        "cancelled",
    ]


@pytest.mark.parametrize(
    "goal, skill, guide, status, expected",
    [
        ("버거를 한 개 담아줘", "shopping/cart", "cart/tabs", "met", "done"),
        ("버거를 담고 주문서를 확인해줘", "shopping/review", "cart/minimum", "pending", "handoff"),
        ("버거를 담고 주문서를 확인해줘", "shopping/review", "cart/minimum", "blocked", "handoff"),
        ("버거를 한 개 담아줘", "shopping/cart", "cart/tabs", None, "handoff"),
    ],
)
@pytest.mark.parametrize(
    "platform,app", [("android", "com.sampleapp"), ("ios", "com.jawebs.baedal")]
)
def test_native_guidance_and_partial_outcome(
    api_client, fixture, api, monkeypatch, goal, skill, guide, status, expected, platform, app
):
    """실제 SDK 요청과 합성 응답. 같은 담기 근거가 있어도 전체 요청이 미완료이면 종료를 거절한다."""
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    monkeypatch.delenv("HEARTS_IPHONE_USE", raising=False)
    headers = headers | {"X-Hearts-Platform": platform}
    if platform == "ios":
        headers["X-Hearts-Mobile-Use"] = "1"
    fixture["start"]["message"] = goal
    fixture["start"]["mobile"].update(platform=platform, allowed_apps=[app], cart_quantity=1)
    path = start(client, headers, fixture)
    turn = fixture["first"]
    screen = turn["screen"]
    screen.update(
        app_key=app,
        elements=[
            dict(id="title", role="text", label="버거", actions=[]),
            dict(id="native-add", role="button", label="담기", actions=["tap"]),
        ],
    )
    replies.append(
        response(call("Choice", op="tap", target="2", text="", direction="", message=""))
    )
    command = client.post(path + "/mobile", headers=headers, json=turn).raise_for_status().json()
    assert command["target"] == "native-add"
    first = json.loads(sent[0]["input"][-1]["content"])
    assert first["goal"] == goal and first["task_skill"]["id"] == skill
    assert first["app_guide"]["id"] == "product/add"
    assert first["screen"]["elements"][1]["actions"] == ["tap"]
    turn["previous"] = dict(command_id=command["command_id"], status="applied")
    turn["turn_id"] += 1
    screen["screen_rev"] += 1
    screen["elements"] = [
        dict(id=f"row-{i}", role="text", label=label, actions=[])
        for i, label in enumerate(("장바구니", "버거", "수량 1개", "최소 주문 금액 부족"))
    ]
    args = dict(op="done", target="2", text="", direction="", message="버거를 담았어요.")
    if status:
        args["goal_status"] = status
    replies.append(response(call("Choice", **args)))
    if expected == "handoff":
        replies.append(
            response(
                call(
                    "Choice",
                    goal_status="blocked",
                    op="handoff",
                    target="",
                    text="",
                    direction="",
                    message="주문서를 확인하지 못했어요.",
                )
            )
        )
    reply = client.post(path + "/mobile", headers=headers, json=turn).raise_for_status().json()
    assert reply["kind"] == expected
    assert len(sent) == (2 if expected == "done" else 3)
    after = json.loads(sent[1]["input"][-1]["content"])
    assert after["previous"]["status"] == "applied"
    assert after["app_guide"]["id"] == guide and after["task_skill"] == first["task_skill"]
    assert "native-add" not in str(sent) and app not in str(sent)
    assert all(not e["actions"] for e in after["screen"]["elements"])
    if expected == "handoff":
        assert "전체 요청" in str(sent[-1]["input"][0])
        assert client.get(path, headers=headers).json()["status"] == "failed"


@pytest.mark.parametrize(
    "receipt,code", [("applied", "model_handoff"), ("unknown", "device_receipt_unknown")]
)
def test_tap_without_visible_result(api_client, fixture, monkeypatch, run_logs, receipt, code):
    client, _, headers = api_client
    app = "org.example.calculator"
    fixture["start"]["message"] = "계산기에서 7을 한 번 눌러 줘"
    fixture["start"]["mobile"].update(platform="android", allowed_apps=[app])
    turn = fixture["first"]
    turn["screen"].update(
        app_key=app,
        elements=[dict(id="key-seven", role="button", label="7", actions=["tap"])],
    )
    message = "입력란의 값을 확인하지 못했어요."
    tap = mobile_use.Choice(op="tap", target="1", text="", direction="", message="")
    handoff = mobile_use.Choice(
        op="handoff", goal_status="blocked", target="", text="", direction="", message=message
    )
    plan = AsyncMock(side_effect=[tap, handoff])
    monkeypatch.setattr(mobile_use.gateway, "structured", plan)
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    path = start(client, headers, fixture)

    def observe():
        return client.post(path + "/mobile", headers=headers, json=turn).raise_for_status().json()

    command = observe()
    assert command["op"] == "tap" and command["target"] == "key-seven"
    turn["previous"] = dict(command_id=command["command_id"], status=receipt)
    turn["turn_id"] += 1
    turn["screen"]["screen_rev"] += 1
    reply = observe()
    assert reply["kind"] == "handoff" and "command_id" not in reply
    assert plan.await_count == (2 if receipt == "applied" else 1)
    if receipt == "applied":
        assert reply["message"] == message
    assert client.get(path, headers=headers).json()["status"] == "failed"
    logs = run_logs()
    (end,) = [e for e in logs if e["stage"] == "task" and e["status"] == "failed"]
    assert end["run_id"] == path.rsplit("/", 1)[-1] and end["error_code"] == code
    assert all(s not in str(logs) for s in (message, "key-seven", app, headers["X-Mobile-Token"]))


def test_model_sdk_request(api_client, fixture, api, monkeypatch, run_logs):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    choice = dict(op="tap", target="2", direction="", message="", text="")
    replies.append(response(call("Choice", **choice)))
    path = start(client, headers, fixture)
    r = client.post(path + "/mobile", json=fixture["first"], headers=headers)
    assert r.json().get("target") == "2", r.text
    assert len(sent) == 1
    raw = json.dumps(sent[0], ensure_ascii=False)
    assert "6900원" in raw and "7500원" in raw
    assert headers["X-Mobile-Token"] not in raw and "shop.example" not in raw
    assert fixture["start"]["mobile"]["session_id"] not in raw
    assert client.post(path + "/cancel", headers=headers, json={}).json()["status"] == "cancelled"
    logs = run_logs()
    (end,) = [e for e in logs if e["stage"] == "task" and e["status"] == "cancelled"]
    assert "error_code" not in end
    assert "6900원" not in str(logs) and headers["X-Mobile-Token"] not in str(logs)


# 합성한 1×1 회색 JPEG. 이미지 라이브러리나 기기 화면을 사용하지 않고 전송 형식을 검사한다.
JPEG = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwg"
    "JC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAA"
    "AAAAAP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AP//Z"
)


def test_vision_sdk_request(api_client, fixture, api, monkeypatch, run_logs, caplog):
    client, key, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"tool_select":"nova","mobile_plan":"openai"}')
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    assert client.get("/api/config", headers=key).json()["mobile_use"]["vision"] is True
    app = "org.example.shop"
    fixture["start"]["mobile"].update(vision=True, allowed_apps=[app])
    path = start(client, headers, fixture)
    turn = fixture["first"]
    screen = turn["screen"]
    screen["app_key"] = app
    screen["elements"][1]["id"] = "native-handle"
    assert client.post(path + "/mobile", json=turn, headers=headers).status_code == 409
    assert not sent
    screen["image_jpeg"] = JPEG
    replies.append(
        response(
            call(
                "VisualChoice",
                scene="main",
                route="proceed",
                op="tap",
                target="2",
                direction="",
                message="",
                text="",
            )
        )
    )
    result = client.post(path + "/mobile", json=turn, headers=headers).raise_for_status()
    assert result.json()["target"] == "native-handle" and JPEG not in result.text
    assert sent[0]["model"] == OPENAI_MODEL_ID
    assert [e["role"] for e in run_logs() if e["stage"] == "llm"] == ["mobile_plan"]
    parts = sent[0]["input"][-1]["content"]
    images = [part["image_url"] for part in parts if part["type"] == "input_image"]
    assert images == ["data:image/jpeg;base64," + JPEG]
    text = next(part["text"] for part in parts if part["type"] == "input_text")
    assert "6900원" in text and "image_jpeg" not in text and JPEG not in text
    for private in (app, "native-handle", headers["X-Mobile-Token"], turn["session_id"]):
        assert private not in str(sent)
    assert client.post(path + "/steer", json=fixture["pause"], headers=headers).status_code == 200
    assert client.post(path + "/mobile", json=turn, headers=headers).status_code == 409
    assert len(sent) == 1
    client.post(path + "/cancel", headers=headers, json={}).raise_for_status()
    assert JPEG not in str(run_logs()) and JPEG not in caplog.text


def test_non_openai_mobile_plan_rejects_image_before_model(api_client, fixture, monkeypatch):
    client, key, headers = api_client
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"tool_select":"openai","mobile_plan":"nova"}')
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    request = AsyncMock()
    monkeypatch.setattr(mobile_use.gateway, "structured", request)
    assert not client.get("/api/config", headers=key).json()["mobile_use"].get("vision")
    app = "org.example.shop"
    fixture["start"]["mobile"].update(vision=True, allowed_apps=[app])
    path = start(client, headers, fixture)
    turn = fixture["first"]
    turn["screen"].update(app_key=app, image_jpeg=JPEG)
    result = client.post(path + "/mobile", json=turn, headers=headers).raise_for_status()
    assert result.json()["kind"] == "handoff"
    request.assert_not_called()


def test_iphone_vision_uses_native_options_and_preserves_device_handles(
    api_client, fixture, api, monkeypatch
):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    app = "com.jawebs.baedal"
    fixture["start"]["message"] = "버거 한 개 담아줘"
    fixture["start"]["mobile"].update(vision=True, allowed_apps=[app], cart_quantity=1)
    path = start(client, headers, fixture)
    turn = fixture["first"]
    turn["screen"].update(
        app_key=app,
        image_jpeg=JPEG,
        elements=[
            dict(id="title", role="text", label="버거", actions=[]),
            dict(
                id="option",
                role="link",
                label="기본",
                context="현재 선택됨 · 크기 필수",
                actions=[],
            ),
            dict(id="basket", role="link", label="담기", actions=["tap"]),
        ],
    )
    replies.append(
        response(
            call(
                "VisualChoice",
                scene="task_sheet",
                route="proceed",
                op="tap",
                target="3",
                direction="",
                text="",
                message="",
            )
        )
    )
    result = client.post(path + "/mobile", json=turn, headers=headers).raise_for_status().json()
    assert result["target"] == "basket" and result["app_key"] == app
    assert len(sent) == 1
    system = str(sent[0]["input"][0])
    assert "Android" not in system and "이미지 없이" not in system and "popup" in system
    parts = sent[0]["input"][-1]["content"]
    assert [p["image_url"] for p in parts if p["type"] == "input_image"] == [
        "data:image/jpeg;base64," + JPEG
    ]
    body = json.loads(next(p["text"] for p in parts if p["type"] == "input_text"))
    assert body["seen"]["required"] == {"크기 필수": "선택됨"}
    assert body["app_guide"]["id"] == "product/options"
    assert body["screen"]["elements"][1]["actions"] == []
    assert app not in str(sent)
    client.post(path + "/cancel", headers=headers, json={}).raise_for_status()


def test_vision_scope_and_payload(api_client, fixture, api, caplog):
    client, _, headers = api_client
    sent, _ = api
    app = "org.example.shop"
    offer = fixture["start"]["mobile"]
    for platform, target in [("ios", "web:shop.example"), ("android", app)]:
        offer.update(platform=platform, allowed_apps=[target], vision=True)
        assert client.post("/api/runs", json=fixture["start"], headers=headers).status_code == 422
    offer.update(platform="ios", allowed_apps=[app])
    offer.pop("vision")
    path = start(client, headers, fixture)
    turn = fixture["first"]
    turn["screen"]["app_key"] = app
    # 정상 JPEG에 주석을 추가해 디코딩한 크기가 32 KiB보다 정확히 한 바이트 크다.
    jpeg = base64.b64decode(JPEG)
    size = 32769 - len(jpeg) - 2
    comment = bytes.fromhex("fffe") + size.to_bytes(2, "big") + bytes(size - 2)
    large = base64.b64encode(jpeg[:2] + comment + jpeg[2:]).decode()
    for value, expected in [("bad_base64!", 422), ("bm90LWpwZWc=", 422), (large, 422), (JPEG, 409)]:
        turn["screen"]["image_jpeg"] = value
        r = client.post(path + "/mobile", json=turn, headers=headers)
        assert r.status_code == expected and value not in r.text and value not in caplog.text
    assert not sent
    client.post(path + "/cancel", headers=headers, json={}).raise_for_status()


def test_timeout(api_client, fixture, monkeypatch, run_logs):
    client, _, headers = api_client
    monkeypatch.setattr(mobile, "TIMEOUT", 0.04)
    path = start(client, headers, fixture)
    time.sleep(0.08)
    assert client.get(path, headers=headers).json()["status"] == "failed"
    assert [e["status"] for e in run_logs() if e["stage"] == "device_response_wait"] == [
        "started",
        "expired",
    ]


def test_search_scroll_and_lost_receipt(api_client, fixture, api, monkeypatch):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    fixture["start"].update(mode="openai", message="딸기 찾아줘")
    path = start(client, headers, fixture)
    for op, target, direction, text in [("type", "3", "", "딸기"), ("scroll", "", "down", "")]:
        replies.append(
            response(
                call("Choice", op=op, target=target, direction=direction, text=text, message="")
            )
        )
    turn = fixture["first"]
    turn["screen"]["elements"].append(
        dict(id="3", label="상품 검색", role="search", actions=["type"])
    )

    def post():
        return client.post(path + "/mobile", json=turn, headers=headers)

    first = post().raise_for_status().json()
    assert first["op"] == "type" and first["target"] == "3" and first["text"] == "딸기"
    assert (
        datetime.now(UTC)
        < datetime.fromisoformat(first["expires_at"])
        <= datetime.now(UTC) + timedelta(seconds=10)
    )
    turn["turn_id"] += 1
    turn["screen"]["screen_rev"] += 1
    assert post().status_code == 409
    turn["previous"] = dict(command_id=first["command_id"], status="applied")
    second = post().raise_for_status().json()
    assert second["op"] == "scroll" and second["direction"] == "down" and "target" not in second
    turn["turn_id"] += 1
    assert post().status_code == 409
    turn["previous"] = dict(command_id=second["command_id"], status="unknown")
    assert post().json()["kind"] == "handoff"
    assert len(sent) == 2 and first["command_id"] not in str(sent)
    assert client.get(path, headers=headers).json()["status"] == "failed"


@pytest.mark.parametrize(
    "reason",
    [
        "unknown_id",
        "duplicate",
        "duplicate_search",
        "write",
        "unrequested_text",
        "no_evidence",
        "bad_model",
        "unchanged",
    ],
)
def test_model_cannot_grant_actions(api_client, fixture, monkeypatch, reason):
    client, _, headers = api_client
    fixture["start"]["mode"] = "openai"
    turn = fixture["first"]
    a, b = turn["screen"]["elements"]
    choice = dict(op="tap", target="1", text="", direction="", message="")
    if reason == "unknown_id":
        choice.update(target="9")
    elif reason == "duplicate":
        a["context"] = b["context"]
    elif reason == "duplicate_search":
        for element in (a, b):
            element.update(role="search", label="검색", context="", actions=["type"])
        choice.update(op="type", text="딸기")
    elif reason == "write":
        a["label"] = "주문하기"
    elif reason == "unrequested_text":
        a.update(role="search", actions=["type"])
        choice.update(op="type", text="모델이 임의로 정한 검색어")
    elif reason == "no_evidence":
        choice.update(op="done", goal_status="met", target="9", message="상품을 열었습니다.")

    async def plan(**kwargs):
        if reason == "bad_model":
            raise ValueError("diagnostic-fixture")
        return mobile_use.Choice(**choice)

    monkeypatch.setattr(mobile_use.gateway, "structured", plan)
    path = start(client, headers, fixture)

    def post():
        return client.post(path + "/mobile", headers=headers, json=turn).raise_for_status().json()

    if reason == "unchanged":
        first = post()
        turn["previous"] = dict(command_id=first["command_id"], status="applied")
        turn["turn_id"] += 1
        turn["screen"]["screen_rev"] += 1
    result = post()
    assert result["kind"] == "handoff" and "diagnostic-fixture" not in str(result)
    assert "command_id" not in result and "target" not in result


def test_resume_requires_new_screen_and_respects_capabilities(api_client, fixture):
    client, _, headers = api_client
    fixture["start"]["mobile"]["capabilities"] = ["elements"]
    fixture["accepted"]["mobile"]["capabilities"] = ["elements"]
    path = start(client, headers, fixture)
    assert client.post(path + "/mobile", json=fixture["first"], headers=headers).status_code == 409
    client.post(path + "/steer", json=fixture["pause"], headers=headers).raise_for_status()
    resume = dict(fixture["pause"], intent_rev=2, event_id=str(uuid4()), kind="resume")
    reply = client.post(path + "/steer", json=resume, headers=headers)
    assert reply.json() == fixture["awaiting"]
    assert client.post(path + "/mobile", json=fixture["poll"], headers=headers).status_code == 409
    assert client.post(path + "/cancel", headers=headers, json={}).json()["status"] == "cancelled"


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_local_element_ids_stay_private_and_cannot_repeat_actions(
    api_client, fixture, api, monkeypatch, platform
):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    choice = dict(op="tap", target="1", text="", direction="", message="")
    # 네이티브 앱에서 누를 수 없는 선택이면 그 항목을 빼고 다시 묻는다. 끝까지 같은 답이면 멈춘다.
    calls = 1 + mobile.NATIVE_CHOICES
    for _ in range(calls):
        replies.append(response(call("Choice", **choice)))
    app_key = "org.example.shop"
    fixture["start"]["mobile"].update(platform=platform, allowed_apps=[app_key])
    path = start(client, headers, fixture) + "/mobile"
    turn = fixture["first"]
    screen = turn["screen"]
    screen["app_key"] = app_key
    target = "native-element-123456789012"
    screen["elements"][0]["id"] = target
    screen["elements"][1]["id"] = "opaque-user-ref"
    first = client.post(path, headers=headers, json=turn).raise_for_status().json()
    assert first.get("target") == target
    turn["turn_id"] += 1
    turn["previous"] = {"command_id": first["command_id"], "status": "applied"}
    # 기기가 항목 ID와 화면 버전만 새로 발급해도 같은 동작을 반복하지 않는다.
    screen["screen_rev"] += 1
    screen["elements"][0]["id"] = "changed-handle"
    again = client.post(path, headers=headers, json=turn).raise_for_status().json()
    assert again["kind"] == "handoff"
    assert len(sent) == calls
    raw = json.dumps(sent, ensure_ascii=False)
    assert "7500원" in raw and "applied" in raw
    for private in (target, "opaque-user-ref", "changed-handle", app_key):
        assert private not in raw


@pytest.mark.parametrize("case", ["repeat", "alternative", "scroll", "discarded", "banner"])
def test_navigation_loop(api_client, fixture, api, monkeypatch, case):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    path = start(client, headers, fixture) + "/mobile"
    turn = fixture["first"]
    screen = turn["screen"]

    def step(target="", direction=""):
        op = "scroll" if direction else "tap"
        replies.append(
            response(call("Choice", op=op, target=target, text="", direction=direction, message=""))
        )
        result = client.post(path, headers=headers, json=turn).raise_for_status().json()
        if result["kind"] == "command":
            turn["previous"] = dict(command_id=result["command_id"], status="applied")
            turn["turn_id"] += 1
            screen["screen_rev"] += 1
        return result

    # 같은 이름의 두 버튼을 주변 문구로 구별한다. 돌아오면 순서와 기기 ID가 달라진다.
    initial = screen["elements"]
    if case == "banner":
        for index, expected in enumerate(["command", "command", "handoff"]):
            screen["elements"] = initial + [
                dict(id="banner", label=f"프로모션 {index}", role="text", actions=[])
            ]
            assert step("1")["kind"] == expected
        return
    if case == "scroll":
        assert step(direction="down").get("direction") == "down"
    else:
        assert step("1").get("target") == "1"
    if case == "discarded":
        turn["previous"]["status"] = "discarded"
    else:
        screen["elements"] = [dict(id="back", label="뒤로가기", role="button", actions=["tap"])]
        if case == "scroll":
            assert step(direction="up").get("direction") == "up"
        else:
            assert step("1").get("target") == "back"
    screen["elements"] = [dict(initial[1], id="other-row"), dict(initial[0], id="first-row")]
    if case == "scroll":
        assert step(direction="down")["kind"] == "handoff"
        assert "direction으로 up만 허용" in json.dumps(sent[-1], ensure_ascii=False)
    elif case == "repeat":
        assert step("2")["kind"] == "handoff"
    elif case == "discarded":
        assert step("2").get("target") == "first-row"
    else:
        assert step("1").get("target") == "other-row"
        data = json.loads(sent[-1]["input"][-1]["content"])
        assert data.pop("task_skill")["id"] == "search/lookup"
        assert set(data) == {"screen", "previous", "goal", "corrections", "capabilities"}
        assert [item["actions"] for item in data["screen"]["elements"]] == [["tap"], []]
        assert "first-row" not in str(sent) and "other-row" not in str(sent)


@pytest.mark.parametrize("late_reply", [False, True])
def test_cancelled_summary_survives_late_model_event(api_client, fixture, monkeypatch, late_reply):
    client, _, headers = api_client
    started, stopped = Event(), Event()

    async def plan(**kwargs):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            if late_reply:
                return mobile_use.Choice(op="tap", target="1", text="", direction="", message="")
            raise
        finally:
            stopped.set()

    monkeypatch.setattr(mobile_use.gateway, "structured", plan)
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 0.01)
    path = start(client, headers, fixture)
    turn = client.post(path + "/mobile", headers=headers, json=fixture["first"]).json()
    assert turn["kind"] == "wait" and started.wait(2)
    cancelled = client.post(path + "/cancel", headers=headers, json={}).raise_for_status().json()
    assert cancelled["status"] == "cancelled" and stopped.wait(2)
    final = client.get(path, headers=headers).raise_for_status().json()
    assert final["status"] == "cancelled"
    assert final["summary"]["event_type"] == "task_cancelled"
    assert final["summary"] == cancelled["summary"]
    assert client.post(path + "/mobile", headers=headers, json=fixture["poll"]).status_code == 409


@pytest.mark.parametrize("late_retry", [False, True])
def test_cart_quantity_and_confirmation(api_client, fixture, api, monkeypatch, late_retry):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    fixture["start"].update(message="배민에서 햄버거 다섯 개 담아줄래?")
    fixture["start"]["mobile"]["cart_quantity"] = 5
    path = start(client, headers, fixture) + "/mobile"
    turn = fixture["first"]
    screen = turn["screen"]
    screen["elements"] = [
        dict(id="name", label="햄버거", role="heading", actions=[]),
        dict(id="count", label="1개", role="text", actions=[]),
        dict(id="plus", label="+", role="button", actions=["tap"]),
        dict(id="add", label="장바구니에 담기", role="button", actions=["tap"]),
    ]
    for count in range(1, 6):
        screen["elements"][1]["label"] = f"{count}개"
        replies.append(
            response(
                call(
                    "Choice",
                    op="tap",
                    target="3" if count < 5 else "4",
                    text="",
                    direction="",
                    message="",
                )
            )
        )
        result = client.post(path, headers=headers, json=turn).raise_for_status().json()
        assert result.get("target") == ("plus" if count < 5 else "add")
        turn["previous"] = dict(command_id=result["command_id"], status="applied")
        turn["turn_id"] += 1
        screen["screen_rev"] += 1
    if late_retry:
        # 일시 정지로 previous를 지운 뒤에도 적용된 담기를 다시 발행하지 않는다.
        steer = path.removesuffix("/mobile") + "/steer"
        resume = dict(fixture["pause"], intent_rev=2, event_id=str(uuid4()), kind="resume")
        for event in (fixture["pause"], resume):
            client.post(steer, headers=headers, json=event).raise_for_status()
        turn["intent_rev"] = 2
        replies.append(
            response(call("Choice", op="tap", target="4", text="", direction="", message=""))
        )
        assert (
            client.post(path, headers=headers, json=turn).raise_for_status().json()["kind"]
            == "handoff"
        )
        return
    screen["elements"] = [
        dict(id="receipt", label="햄버거 5개를 장바구니에 담았어요", role="text", actions=[])
    ]
    replies.append(
        response(
            call(
                "Choice",
                goal_status="met",
                op="done",
                target="1",
                text="",
                direction="",
                message="햄버거 5개를 담았어요.",
            )
        )
    )
    assert client.post(path, headers=headers, json=turn).raise_for_status().json()["kind"] == "done"
    assert len(sent) == 6


@pytest.mark.parametrize(
    "quantity,label,count,context",
    [
        (None, "장바구니에 담기", "5개", ""),
        (None, "수량 늘리기", "1개", ""),
        (5, "담기", "4개", ""),
        (5, "수량 늘리기", "5개", ""),
        (5, "−", "2개", ""),
        (5, "담기", "햄버거", ""),
        (5, "장바구니 비우고 담기", "5개", ""),
        (5, "담기", "5개", "즉시 결제"),
        (5, "주문하기", "5개", ""),
        (5, "담기 및 결제", "5개", ""),
        (5, "삭제", "5개", ""),
    ],
)
def test_cart_denied(fixture, quantity, label, count, context):
    screen = mobile.Screen.model_validate(fixture["first"]["screen"])
    button, current = screen.elements
    button.label = label
    button.context = context
    current.label = count
    choice = mobile_use.Choice(op="tap", target=button.id, text="", direction="", message="")
    with pytest.raises(ValueError):
        mobile_use.validate(
            choice, screen, ["tap"], ["장바구니에 5개 담아줘"], cart_quantity=quantity
        )


def test_cart_requires_fresh_evidence(fixture):
    screen = mobile.Screen.model_validate(fixture["first"]["screen"])
    button, current = screen.elements
    instructions = ["배민에서 햄버거 찾아줘", "거기서 다섯 개만 담자"]
    button.label = "5개 20,000원 담기"
    current.label = "수량 5개"
    tap = mobile_use.Choice(op="tap", target=button.id, text="", direction="", message="")
    done = mobile_use.Choice(
        goal_status="met",
        op="done",
        target=current.id,
        text="",
        direction="",
        message="5개 담았어요.",
    )

    def check(choice, **kwargs):
        return mobile_use.validate(choice, screen, ["tap"], instructions, cart_quantity=5, **kwargs)

    assert check(tap) == {"target": button.id}
    with pytest.raises(ValueError):
        check(tap, cart_sent=True)
    with pytest.raises(ValueError):
        check(done, cart_applied=True)
    current.label = "장바구니에 3개를 담았어요"
    with pytest.raises(ValueError):
        check(done, cart_applied=True)
    current.label = "장바구니에 5개를 담았어요"
    with pytest.raises(ValueError):
        check(done)


@pytest.mark.parametrize("quantity", [None, 5])
def test_cart_steering_replaces_scope(api_client, fixture, monkeypatch, quantity):
    client, _, headers = api_client
    fixture["start"]["mobile"]["cart_quantity"] = 2
    path = start(client, headers, fixture)

    observed = []

    async def plan(**kwargs):
        data = json.loads(kwargs["messages"][-1].content)
        observed.append(data.get("cart_quantity"))
        return mobile_use.Choice(op="tap", target="1", text="", direction="", message="")

    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    monkeypatch.setattr(mobile_use.gateway, "structured", plan)
    client.post(path + "/steer", headers=headers, json=fixture["pause"]).raise_for_status()
    change = dict(fixture["update"], text="다섯 개로 해줘")
    if quantity is not None:
        change["cart_quantity"] = quantity
    client.post(path + "/steer", headers=headers, json=change).raise_for_status()
    turn = fixture["fresh"]
    del turn["previous"]
    button, count = turn["screen"]["elements"]
    button["label"] = "장바구니에 담기"
    count["label"] = "5개"
    result = client.post(path + "/mobile", headers=headers, json=turn).raise_for_status().json()
    assert observed == [quantity]
    assert result["kind"] == ("command" if quantity else "handoff")


def test_visual_routes_reobserve_popup_detail_and_home(api_client, fixture, api, monkeypatch):
    client, _, headers = api_client
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    app = "org.example.shop"
    fixture["start"]["mobile"].update(vision=True, allowed_apps=[app])
    path = start(client, headers, fixture)
    turn = fixture["first"]
    screen = turn["screen"]
    screen.update(app_key=app, image_jpeg=JPEG)

    def observe(scene, route, labels, index):
        screen["elements"] = [
            dict(id=f"native-{i}", label=name, role="button", actions=["tap"])
            for i, name in enumerate(labels, 1)
        ]
        replies.append(
            response(
                call(
                    "VisualChoice",
                    scene=scene,
                    route=route,
                    op="tap",
                    target=str(index),
                    direction="",
                    message="",
                    text="",
                )
            )
        )
        reply = client.post(path + "/mobile", json=turn, headers=headers).raise_for_status().json()
        if reply["kind"] == "command":
            turn["previous"] = dict(command_id=reply["command_id"], status="applied")
            screen["screen_rev"] += 1
            turn["turn_id"] += 1
        return reply

    assert observe("popup", "dismiss", ["홈", "닫기"], 2)["target"] == "native-2"
    assert observe("detail", "home", ["홈", "상세"], 1)["target"] == "native-1"
    prompt = sent[-1]["input"][-1]["content"][0]["text"]
    assert '"scene":"popup"' in prompt and '"route":"dismiss"' in prompt
    assert observe("main", "proceed", ["홈", "검색"], 2)["target"] == "native-2"
    assert observe("popup", "dismiss", ["허용", "닫기"], 1)["kind"] == "handoff"


@pytest.mark.parametrize(
    "scene,route,label",
    [
        ("popup", "proceed", "검색"),
        ("blocked", "dismiss", "닫기"),
        ("main", "home", "홈"),
        ("detail", "back", "결제"),
        ("detail", "proceed", "홈"),
        ("popup", "home", "홈"),
    ],
)
def test_visual_route_refuses_obscured_or_mismatched_control(scene, route, label):
    from app.interaction.mobile_use import VisualChoice, _check_route

    choice = VisualChoice(
        scene=scene, route=route, op="tap", target="1", direction="", message="", text=""
    )
    with pytest.raises(ValueError):
        _check_route(choice, label)
