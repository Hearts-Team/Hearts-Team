"""위치는 필요할 때만 한 번 요청하고, 줄인 좌표만 카카오에 보낸다."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.contracts import ToolOutcome
from app.integration.connectors import kakao_local
from app.interaction import nearby

# 실제 사용자와 무관한 가상 좌표
HERE = 37.123456, 127.654321


def place(name, latitude, longitude, **fields):
    return {
        "id": "1",
        "place_name": name,
        "category_name": "음식점 > 카페",
        "address_name": "가상시 가상동 1",
        "road_address_name": "가상시 가상로 1",
        "phone": "",
        "place_url": "http://place.map.kakao.com/1",
        "x": str(longitude),
        "y": str(latitude),
        "distance": "999",
    } | fields


def found(*places):
    return httpx.Response(200, json={"meta": {"is_end": True}, "documents": list(places)})


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setenv("KAKAO_REST_API_KEY", "fixture-only")
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "HEARTS_BROWSER"):
        monkeypatch.delenv(name, raising=False)
    mock = AsyncMock()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    return mock


def call(locate=None, **args):
    spec = nearby.nearby_tool(locate)
    result = asyncio.run(
        spec.ainvoke({"name": spec.name, "args": args, "type": "tool_call", "id": "1"})
    )
    return result.text, result.artifact


def test_sends_rounded_point_and_ranks_from_the_real_one(send):
    send.return_value = found(
        place("먼 카페", HERE[0] + 0.002, HERE[1]), place("가까운 카페", HERE[0] + 0.001, HERE[1])
    )
    text, outcome = call(AsyncMock(return_value=HERE), query="카페")
    request = send.await_args.args[0]
    assert request.method == "GET" and request.url.path == "/v2/local/search/category.json"
    assert request.headers["authorization"] == "KakaoAK fixture-only"
    assert dict(request.url.params) == {
        "size": "15",
        "y": "37.123",
        "x": "127.654",
        "radius": "1000",
        "sort": "distance",
        "category_group_code": "CE7",
    }
    assert outcome == ToolOutcome.SUCCEEDED
    result = json.loads(text)
    assert [(p["name"], p["distance_m"]) for p in result["places"]] == [
        ("가까운 카페", 110),
        ("먼 카페", 220),
    ]
    assert result["places"][0]["url"] == "https://place.map.kakao.com/1"
    assert ".0" not in text  # 거리는 정수로 보인다
    assert "37.1" not in text and "127.6" not in text


def test_named_place_never_asks_for_the_device_location(send):
    locate = AsyncMock()
    send.side_effect = [found(place("가상역", *HERE)), found(place("돈까스집", *HERE))]
    text, outcome = call(locate, query="돈까스", near="가상역")
    locate.assert_not_awaited()
    first, second = (c.args[0].url for c in send.await_args_list)
    assert dict(first.params) == {"size": "15", "query": "가상역"}
    assert second.path.endswith("/keyword.json") and second.params["query"] == "돈까스"
    assert outcome == ToolOutcome.SUCCEEDED
    assert json.loads(text)["center"] == {"name": "가상역", "address": "가상시 가상로 1"}


def test_two_searches_share_one_location_request(send):
    locate = AsyncMock(return_value=HERE)
    send.return_value = found()
    spec = nearby.nearby_tool(locate)

    async def both():
        await asyncio.gather(*(spec.ainvoke({"query": query}) for query in ("카페", "약국")))

    asyncio.run(both())
    locate.assert_awaited_once()


@pytest.mark.parametrize("locate", [None, AsyncMock(return_value=None)])
def test_without_location_nothing_is_sent(send, locate):
    assert call(locate, query="카페") == (nearby.NO_LOCATION, ToolOutcome.FAILED)
    send.assert_not_awaited()


@pytest.mark.parametrize("args", [{"query": "010-1234-5678"}, {"query": "카페", "near": "a@b.kr"}])
def test_private_text_is_not_sent(send, args):
    assert call(AsyncMock(return_value=HERE), **args)[1] == ToolOutcome.FAILED
    send.assert_not_awaited()


@pytest.mark.parametrize(
    "reply", [httpx.Response(401), httpx.Response(200, json={}), httpx.ConnectError("37.123")]
)
def test_provider_failure_is_not_an_empty_result(send, reply):
    send.side_effect = [reply]
    text, outcome = call(AsyncMock(return_value=HERE), query="카페")
    assert outcome == ToolOutcome.FAILED and "37" not in text


def test_kakao_categories_are_known_codes():
    assert kakao_local.CATEGORIES["카페"] == "CE7"
    assert all(len(code) == 3 for code in kakao_local.CATEGORIES.values())
