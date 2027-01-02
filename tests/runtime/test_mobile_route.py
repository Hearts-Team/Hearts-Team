"""앱 이름·동사 필터 없이 서버가 받은 원문과 직전 작업으로만 판단한다."""

import asyncio
import json
from uuid import uuid4

import pytest

from app.contracts.mobile_use import RouteRequest
from app.core.config import ModelRole
from app.core.usage import UsageTracker
from app.interaction import mobile_route

from .api_helpers import issue, shared_client, wait_for_run
from .openai_helpers import call, message, response

PATH = "/api/runs/mobile-route"
IOS = {"X-Hearts-Platform": "ios", "X-Hearts-Mobile-Use": "1"}


@pytest.fixture
def routing(proxy, engine):
    with shared_client(proxy) as client:
        client.headers["X-Hearts-Platform"] = "android"
        yield client, {"X-API-Key": issue(client)["api_key"]}


@pytest.mark.parametrize("platform", ["android", "ios"])
def test_route_uses_current_text_and_optional_previous_request(routing, api, monkeypatch, platform):
    client, headers = routing
    monkeypatch.delenv("HEARTS_IPHONE_USE", raising=False)
    if platform == "ios":
        headers |= IOS
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    previous = {"app": "테스트 가게", "message": "테스트 가게 앱을 열어 딸기를 찾아"}
    for body, basis, result in (
        (
            {"message": previous["message"]},
            "current",
            dict(
                kind="device",
                app=previous["app"],
                goal=previous["message"],
                cart_quantity=None,
                message="",
            ),
        ),
        (
            {"message": "방금 본 거 다섯 팩으로 챙겨 둘래?", "previous": previous},
            "previous",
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
            "none",
            dict(kind="chat", app="", goal="", cart_quantity=None, message=""),
        ),
        (
            {"message": "휴대폰 앱에서 상품을 담아 줘"},
            "current",
            dict(kind="clarify", app="", goal="", cart_quantity=None, message="어느 앱인가요?"),
        ),
    ):
        choice = dict(device_basis=basis, **result)
        if platform == "ios":
            choice["required_action"] = "native_app" if basis != "none" else "other"
        replies.append(response(call("RouteChoice", **choice)))
        routed = client.post(PATH, headers=headers, json=body)
        assert routed.status_code == 200, routed.text
        assert routed.json() == result | {"app_names": []}
        assert json.loads(sent[-1]["input"][-1]["content"]) == body
    rules = json.dumps(sent[0]["input"][:-1], ensure_ascii=False)
    assert "Iris" in rules and "Hearts" not in rules
    assert len(sent) == 4
    usage = client.get("/api/runs/usage", headers=headers).json()["total"]
    assert usage["requests"] == len(sent)
    assert usage["total_tokens"] == 64
    assert client.get("/api/config", headers=headers).json()["mobile_use"]["routing"]


@pytest.mark.parametrize(
    "text,action,basis,kind",
    [
        ("브라우저로 가상마켓에서 과일 가격을 비교해 줘", "browser", "current", "device"),
        ("그 매장에 전화해서 영업시간 물어봐", "phone", "previous", "clarify"),
        ("가상마켓 번호 찾아서 전화 예약해 줘", "phone", "current", "device"),
        ("그 근처 카페를 지도에 보여 줘", "other", "previous", "device"),
        ("SSG.com에서 과일 가격 비교해 줘", None, "current", "device"),
        ("아까 본 상품을 담아 줘", "native_app", "none", "clarify"),
    ],
)
def test_ios_requires_native_action_even_when_model_suggests_device(
    routing, api, monkeypatch, text, action, basis, kind
):
    client, headers = routing
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    body = {
        "message": text,
        "previous": {"app": "가상마켓", "message": "가상마켓 앱을 열어 과일을 찾아 줘"},
    }
    # 기기 작업이나 확인 질문이 섞여도 채팅의 전용 도구를 쓸 기회를 보존한다.
    replies.append(
        response(
            call(
                "RouteChoice",
                **({"required_action": action} if action else {}),
                device_basis=basis,
                kind=kind,
                app="가상마켓",
                app_names=["Market"],
                goal=text,
                cart_quantity=1,
                message="어느 앱인가요?",
            )
        )
    )
    result = client.post(PATH, headers=headers | IOS, json=body).raise_for_status().json()
    assert result == dict(
        kind="chat", app="", app_names=[], goal="", cart_quantity=None, message=""
    )
    assert not client.app_state["runs"]
    (request,) = sent
    assert json.loads(request["input"][-1]["content"]) == body
    rules = json.dumps(request["input"][:-1], ensure_ascii=False)
    assert "browser_use" in rules and "make_phone_call" in rules
    assert "웹 요청 중 예외" not in rules and "앱만 특정되면" not in rules


def test_ios_chat_offers_browser_and_phone_tools(proxy, engine, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("KAT_API_KEY", "fake")
    sent, replies = api
    text = "브라우저로 가상 매장 번호를 찾아서 영업시간을 전화로 물어봐"
    replies.extend(
        [
            response(
                call(
                    "RouteChoice",
                    required_action="phone",
                    device_basis="current",
                    kind="device",
                    app="전화",
                    goal=text,
                    cart_quantity=None,
                    message="",
                )
            ),
            response(message("가상 매장 이름을 알려 주세요.")),
        ]
    )
    with shared_client(proxy) as client:
        # 워커를 띄우지 않고 일반 실행에 등록된 도구까지만 확인한다.
        monkeypatch.setenv("HEARTS_BROWSER", "1")
        headers = IOS | {"X-API-Key": issue(client)["api_key"]}
        route = client.post(PATH, headers=headers, json={"message": text}).raise_for_status()
        assert route.json()["kind"] == "chat"
        # iOS는 chat일 때만 원문을 일반 실행으로 보낸다.
        start = client.post(
            "/api/runs", headers=headers, json={"message": text, "request_id": str(uuid4())}
        ).raise_for_status()
        wait_for_run(client, f"/api/runs/{start.json()['run_id']}", "completed", headers=headers)
    decision, chat = sent
    assert "required_action" in decision["tools"][0]["parameters"]["properties"]
    assert {"browser_use", "make_phone_call"} <= {tool["name"] for tool in chat["tools"]}


@pytest.mark.parametrize(
    "text,app",
    [
        ("이번 토요일 내 일정 알려줘", ""),
        ("두 예약을 캘린더에 넣고 내일 오전 9시에 알려 줘.", ""),
        ("아까 본 공방으로 오후 세 시부터 세 명 한 시간 예약해 줘.", ""),
        ("테스트 예약 앱을 열어 공방 빈자리 찾아 줘.", "테스트 예약"),
        ("테스트 달력 앱을 열어서 다음 달 화면으로 넘겨 줘.", "테스트 달력"),
        ("웹에서 과일 가격을 비교해 줘.", ""),
        ("SSG.com에서 과일 가격을 비교해 줘.", "SSG.com"),
    ],
)
def test_route_distinguishes_iris_tools_and_external_apps(routing, api, monkeypatch, text, app):
    client, headers = routing
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    result = dict(
        kind="device" if app else "chat",
        app=app,
        goal=text if app else "",
        cart_quantity=None,
        message="",
    )
    replies.append(
        response(call("RouteChoice", device_basis="current" if app else "none", **result))
    )
    body = {"message": text}
    routed = client.post(PATH, headers=headers, json=body)
    assert routed.raise_for_status().json() == result | {"app_names": []}
    (request,) = sent
    assert json.loads(request["input"][-1]["content"]) == body
    rules = json.dumps(request["input"][:-1], ensure_ascii=False)
    assert "본인 일정 조회" in rules and "예약을 캘린더에 저장" in rules
    assert "특정 외부 앱" in rules
    assert "매장 후보 선택과 예약 요청" in rules and "예약 앱을 묻지 않는다" in rules
    assert "SSG.com" in rules and "앱을 열라는 말이 없어도 device_basis는 current" in rules


@pytest.mark.parametrize(
    "text,basis,kind,stale_device",
    [
        ("그렇게 할게", "none", "clarify", True),
        ("아까보다 조금 늦게", "none", "device", True),
        ("다음에 할래", "previous", "clarify", False),
        ("A little longer please", "previous", "device", False),
    ],
)
def test_missing_device_basis_defers_to_chat(
    routing, api, monkeypatch, text, basis, kind, stale_device
):
    client, headers = routing
    sent, replies = api
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    body = {"message": text}
    if stale_device:
        body["previous"] = {"app": "테스트 가게", "message": "테스트 가게에서 과일을 찾아"}
    replies.append(
        response(
            call(
                "RouteChoice",
                device_basis=basis,
                kind=kind,
                app="테스트 가게",
                goal="과일 담기",
                cart_quantity=2,
                message="어떤 앱에서 할까요?",
            )
        )
    )
    result = client.post(PATH, headers=headers, json=body).raise_for_status().json()
    assert result == dict(
        kind="chat", app="", app_names=[], goal="", cart_quantity=None, message=""
    )
    (request,) = sent
    assert json.loads(request["input"][-1]["content"]) == body
    assert "기기 작업과의 연결" in json.dumps(request["input"][:-1], ensure_ascii=False)
    assert not client.app_state["runs"]


def test_no_screen_or_action_on_invalid_route(routing, monkeypatch):
    client, headers = routing
    body = {"message": "가상의 기기 명령"}
    assert client.post(PATH, json=body).status_code == 401
    for bad in (
        {"screen": "비공개"},
        {"message": " "},
        {"previous": {"app": "상점"}},
        {"cart_only": True},
        {"device_basis": "current"},
    ):
        r = client.post(PATH, headers=headers, json=body | bad)
        assert r.status_code == 422 and "비공개" not in r.text

    async def invalid(*, role, context, schema, messages):
        assert role == ModelRole.TOOL_SELECT
        assert context.quota_subject and context.meter and context.routes
        return schema(
            device_basis="current",
            kind="device",
            app="테스트",
            goal="",
            cart_quantity=3,
            message="",
        )

    monkeypatch.setattr(mobile_route.gateway, "structured", invalid)
    r = client.post(PATH, headers=headers, json=body)
    assert r.status_code == 503 and "테스트" not in r.text


def test_cart_permission_applies_only_to_the_call_that_asks_for_it(monkeypatch):
    calls = []

    async def structured(*, schema, messages, **options):
        calls.append((messages[0].content, options))
        return schema(
            device_basis="none", kind="chat", app="", goal="", cart_quantity=None, message=""
        )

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
        device_basis="current",
        kind=kind,
        message=message,
        app="가상 상점",
        goal="담기",
        cart_quantity=5,
    ).route(RouteRequest(message="가상 상점에서 담아 줘"))
    assert result.kind == kind and result.message == message
    assert result.app == result.goal == "" and result.cart_quantity is None


def test_other_app_names_reach_the_phone_only_for_a_device_task():
    names = ["네이버 지도", " NAVER Maps ", "네이버 맵", "네이버 지도", "", "a\nb", "x" * 121]
    choice = mobile_route.RouteChoice(
        device_basis="current",
        kind="device",
        app="네이버 맵",
        app_names=names + [f"지도 {i}" for i in range(20)],
        goal="네이버 맵에서 강남역 찾아줘",
        cart_quantity=None,
        message="",
    )
    request = RouteRequest(message="네이버 맵에서 강남역 찾아줘")
    route = choice.route(request)
    assert route.app == "네이버 맵" and route.app_names[:2] == ["네이버 지도", "NAVER Maps"]
    assert len(route.app_names) == 10
    assert choice.model_copy(update={"kind": "chat"}).route(request).app_names == []
