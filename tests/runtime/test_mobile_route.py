"""앱 이름·동사 필터 없이 서버가 받은 원문과 직전 작업으로만 판단한다."""

import asyncio
import json

import pytest

from app.contracts.mobile_use import RouteRequest
from app.core.config import ModelRole
from app.core.usage import UsageTracker
from app.interaction import mobile_route

from .api_helpers import issue, shared_client
from .openai_helpers import call, response

PATH = "/api/runs/mobile-route"


@pytest.fixture
def routing(proxy, engine):
    with shared_client(proxy) as client:
        yield client, {"X-API-Key": issue(client)["api_key"]}


def test_route_uses_current_text_and_optional_previous_request(routing, api, monkeypatch):
    client, headers = routing
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    previous = {"app": "테스트 가게", "message": "테스트 가게에서 딸기를 찾아"}
    for body, result in (
        (
            {"message": "방금 본 거 다섯 팩으로 챙겨 둘래?", "previous": previous},
            dict(
                kind="device",
                app="테스트 가게",
                goal="딸기 다섯 팩 담기",
                cart_quantity=5,
                message="",
            ),
        ),
        (
            {"message": "테스트 가게 사용법이 궁금해"},
            dict(kind="chat", app="", goal="", cart_quantity=None, message=""),
        ),
        (
            {"message": "거기에 담아"},
            dict(kind="clarify", app="", goal="", cart_quantity=None, message="어느 앱인가요?"),
        ),
    ):
        replies.append(response(call("RouteChoice", **result)))
        routed = client.post(PATH, headers=headers, json=body)
        assert routed.status_code == 200, routed.text
        assert routed.json() == result
        assert json.loads(sent[-1]["input"][-1]["content"]) == body
    assert len(sent) == 3
    usage = client.get("/api/runs/usage", headers=headers).json()["total"]
    assert usage["requests"] == len(sent)
    assert usage["total_tokens"] == 48
    assert client.get("/api/config", headers=headers).json()["mobile_use"]["routing"]


def test_no_screen_or_action_on_invalid_route(routing, monkeypatch):
    client, headers = routing
    body = {"message": "가상의 기기 명령"}
    assert client.post(PATH, json=body).status_code == 401
    for bad in (
        {"screen": "비공개"},
        {"message": " "},
        {"previous": {"app": "상점"}},
        {"cart_only": True},
    ):
        r = client.post(PATH, headers=headers, json=body | bad)
        assert r.status_code == 422 and "비공개" not in r.text

    async def invalid(*, role, context, schema, messages):
        assert role == ModelRole.TOOL_SELECT
        assert context.quota_subject and context.meter and context.routes
        return schema(kind="device", app="테스트", goal="", cart_quantity=3, message="")

    monkeypatch.setattr(mobile_route.gateway, "structured", invalid)
    r = client.post(PATH, headers=headers, json=body)
    assert r.status_code == 503 and "테스트" not in r.text


def test_cart_permission_applies_only_to_the_call_that_asks_for_it(monkeypatch):
    calls = []

    async def structured(*, schema, messages, **options):
        calls.append((messages[0].content, options))
        return schema(kind="chat", app="", goal="", cart_quantity=None, message="")

    monkeypatch.setattr(mobile_route.gateway, "structured", structured)
    request = RouteRequest(message="가상 상점에서 비누 하나 사 줘")
    model = object()

    async def run():
        await mobile_route.classify(request, UsageTracker(), model=model, cart_only=True)
        await mobile_route.classify(request, UsageTracker())

    asyncio.run(run())
    (scoped, scoped_options), (normal, normal_options) = calls
    assert scoped_options["model"] is model and scoped_options["delays"] == ()
    assert mobile_route.CART_ONLY_RULES in scoped
    assert normal == mobile_route.RULES
    assert normal_options.keys() == {"role", "context"}


@pytest.mark.parametrize("kind,message", [("chat", ""), ("clarify", "어느 앱인가요?")])
def test_non_device_decisions_never_return_actions(kind, message):
    result = mobile_route.RouteChoice(
        kind=kind, message=message, app="가상 상점", goal="담기", cart_quantity=5
    ).route()
    assert result.kind == kind and result.message == message
    assert result.app == result.goal == "" and result.cart_quantity is None
