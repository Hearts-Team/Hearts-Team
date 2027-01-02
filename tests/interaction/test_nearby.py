"""위치는 필요할 때만 한 번 요청하고, 줄인 좌표만 카카오에 보낸다."""

import asyncio
import json
import re
import time
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.contracts import MapPlace, MapPoint, NearbyMap, ToolOutcome
from app.integration.connectors import kakao_local
from app.interaction import nearby
from app.playground import app
from app.runtime import runs
from tests.runtime.api_helpers import wait_for_run

from .computer_use.test_preview import Script, tool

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


@pytest.fixture
def client():
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        yield client


def call(locate=None, found=None, **args):
    spec = nearby.nearby_tool(locate, found)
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


def test_map_keeps_only_places_in_the_answer(send):
    places = [
        place(
            f"가상 카페 {i}",
            HERE[0] + i / 1000,
            HERE[1],
            place_url=f"http://place.map.kakao.com/{i}",
        )
        for i in range(1, 8)
    ]
    maps = []
    send.return_value = found(*places, place("링크 없음", *HERE, place_url="https://example.com/1"))
    text, _ = call(AsyncMock(return_value=HERE), maps.append, query="카페")
    # 모델은 좌표를 받지 않고, 앱에 보내는 지도에도 사용자의 위치는 없다.
    assert "latitude" not in text and maps[0].center is None
    shown = maps[0].shown("가상 카페 3과 가상 카페 1을 추천해요.")
    assert [p.name for p in shown.places] == ["가상 카페 1", "가상 카페 3"]
    assert shown.places[0].url == "https://place.map.kakao.com/1"
    assert shown.places[0].distance_m == 110
    # 답변에 이름이 없으면 가까운 5곳을 보여 준다. 카카오맵 장소가 아닌 링크는 보내지 않는다.
    assert [p.name for p in maps[0].shown("다섯 곳을 찾았어요.").places] == [
        f"가상 카페 {i}" for i in range(1, 6)
    ]
    assert nearby.Found(center=None, places=[]).shown("없어요.") is None


def test_map_marks_the_named_place_and_merges_the_same_center(send):
    maps = []
    station = place("가상역", *HERE)
    for name in ("돈까스집", "약국"):
        number = len(maps) + 1
        link = f"https://place.map.kakao.com/{number}"
        send.side_effect = [found(station), found(place(name, *HERE, place_url=link))]
        call(None, maps.append, query=name, near="가상역")
    merged = maps[0].merged(maps[0]).merged(maps[1])
    assert merged.center.name == "가상역"
    assert [p.name for p in merged.places] == ["돈까스집", "약국"]
    other = nearby.Found(center=None, places=maps[1].places)
    assert maps[0].merged(other) is other


def test_widens_only_when_nothing_is_close(send):
    send.side_effect = [found(), found(place("먼 모텔", HERE[0] + 0.02, HERE[1]))]
    text, outcome = call(AsyncMock(return_value=HERE), query="모텔")
    assert [c.args[0].url.params["radius"] for c in send.await_args_list] == ["1000", "3000"]
    assert outcome == ToolOutcome.SUCCEEDED and json.loads(text)["radius_m"] == 3000


def test_leaves_out_parking_lots_unless_asked(send):
    lot = place("가상모텔 주차장", *HERE, category_name="교통,수송 > 교통시설 > 주차장")
    motel = place("가상모텔", *HERE, category_name="여행 > 숙박 > 모텔")
    send.side_effect = [found(lot), found(lot, motel), found(lot)]
    near = json.loads(call(AsyncMock(return_value=HERE), query="모텔")[0])
    assert near["radius_m"] == 3000 and [p["name"] for p in near["places"]] == ["가상모텔"]
    parking = json.loads(call(AsyncMock(return_value=HERE), query="모텔 주차장")[0])
    assert [p["name"] for p in parking["places"]] == ["가상모텔 주차장"]


def test_stops_at_the_widest_radius(send):
    send.return_value = found()
    text, outcome = call(AsyncMock(return_value=HERE), query="모텔")
    assert [c.args[0].url.params["radius"] for c in send.await_args_list] == [
        "1000",
        "3000",
        "10000",
    ]
    assert outcome == ToolOutcome.SUCCEEDED and json.loads(text)["places"] == []


def test_keeps_the_distance_the_user_named(send):
    send.return_value = found()
    text, _ = call(AsyncMock(return_value=HERE), query="모텔", radius_m=500)
    send.assert_awaited_once()
    assert json.loads(text)["radius_m"] == 500


def show(*names, found=None):
    spec = nearby.map_tool(found)
    args = {"places": list(names)}
    result = asyncio.run(
        spec.ainvoke({"name": spec.name, "args": args, "type": "tool_call", "id": "1"})
    )
    return result.text, result.artifact


def test_shows_named_places_without_the_device_location(send):
    maps = []
    link = "https://place.map.kakao.com/7"
    send.side_effect = [found(place("가상역 2호선", *HERE, place_url=link)), found()]
    text, outcome = show("가상역", "없는 곳", found=maps.append)
    assert [dict(c.args[0].url.params) for c in send.await_args_list] == [
        {"size": "15", "query": "가상역"},
        {"size": "15", "query": "없는 곳"},
    ]
    result = json.loads(text)
    assert outcome == ToolOutcome.SUCCEEDED and result["not_found"] == ["없는 곳"]
    assert result["shown"][0]["asked"] == "가상역" and "latitude" not in text
    # 답변이 다른 이름으로 불러도 고른 장소는 지도에 남는다.
    shown = maps[0].shown("거기는 가상시에 있어요.")
    assert [(p.name, p.distance_m) for p in shown.places] == [("가상역 2호선", None)]


def test_asking_for_a_place_replaces_the_earlier_search(send):
    around, chosen = [], []
    send.return_value = found(place("가상 카페", *HERE, place_url="https://place.map.kakao.com/1"))
    call(AsyncMock(return_value=HERE), around.append, query="카페")
    show("가상역", found=chosen.append)
    assert around[0].merged(chosen[0]) is chosen[0]


@pytest.mark.parametrize("name", ["010-1234-5678", "a@b.kr", " "])
def test_private_text_is_not_shown_on_a_map(send, name):
    assert show("가상역", name)[1] == ToolOutcome.FAILED
    send.assert_not_awaited()


def test_map_lookup_failure_is_not_a_missing_place(send):
    send.return_value = httpx.Response(401)
    assert "not_found" not in show("가상역")[0]
    send.return_value = found()
    text, outcome = show("없는 곳")
    assert json.loads(text)["not_found"] == ["없는 곳"] and outcome == ToolOutcome.FAILED


def test_looking_again_removes_the_wrong_place(send):
    maps = []
    replies = [
        found(place(name, *HERE, place_url=f"https://place.map.kakao.com/{number}"))
        for number, name in enumerate(("가상빵집 첫째점", "가상빵집 둘째점"), 1)
    ]
    send.side_effect = [*replies, found()]
    for name in ("가상빵집", "둘째 가상빵집", "셋째 가상빵집"):
        show(name, found=maps.append)
    again = maps[0].merged(maps[1])
    assert [p.name for p in again.shown("둘째점이에요.").places] == ["가상빵집 둘째점"]
    assert again.merged(maps[2]).shown("찾지 못했어요.") is None


def test_nothing_around_a_shown_place_keeps_the_place(send):
    maps = []
    palace = place("가상궁", *HERE)
    send.side_effect = [found(palace), found(palace), found()]
    show("가상궁", found=maps.append)
    call(None, maps.append, query="약국", near="가상궁", radius_m=500)
    assert maps[0].merged(maps[1]) is maps[0]


def test_one_failed_lookup_keeps_the_other_places(send):
    maps = []
    send.side_effect = [found(place("가상역", *HERE)), httpx.Response(500)]
    text, outcome = show("가상역", "가상궁", found=maps.append)
    result = json.loads(text)
    assert outcome == ToolOutcome.SUCCEEDED
    assert result["failed"] == ["가상궁"] and result["not_found"] == []
    assert [p.name for p in maps[0].places] == ["가상역"]


def test_two_names_of_one_place_make_one_pin(send):
    maps = []
    send.return_value = found(place("가상역 2호선", *HERE))
    show("가상역", "가상역 2호선", found=maps.append)
    assert [p.name for p in maps[0].places] == ["가상역 2호선"]


def test_shows_the_place_not_its_parking_lot(send):
    lot = place("가상궁 주차장", *HERE, category_name="교통,수송 > 교통시설 > 주차장")
    send.side_effect = [found(lot, place("가상궁", *HERE)), found(lot), found(lot)]
    assert json.loads(show("가상궁")[0])["shown"][0]["name"] == "가상궁"
    assert json.loads(show("가상궁")[0])["not_found"] == ["가상궁"]
    assert json.loads(show("가상궁 주차장")[0])["shown"][0]["name"] == "가상궁 주차장"


def test_tells_the_model_about_places_with_the_same_name(send):
    markets = [
        place(
            "가상시장",
            *HERE,
            place_url=f"https://place.map.kakao.com/{number}",
            road_address_name=f"가상{number}시",
        )
        for number in range(1, 7)
    ]
    send.return_value = found(*markets, place("가상시장 약국", *HERE))
    shown = json.loads(show("가상시장")[0])["shown"]
    assert shown[0]["address"] == "가상1시"
    assert shown[0]["same_name"] == ["가상2시", "가상3시", "가상4시"]


def here(locate, found=None):
    spec = nearby.here_tool(locate, found)
    result = asyncio.run(
        spec.ainvoke({"name": spec.name, "args": {}, "type": "tool_call", "id": "1"})
    )
    return result.text, result.artifact


def test_shows_only_the_users_own_position(send):
    maps = []
    text, outcome = here(AsyncMock(return_value=HERE), maps.append)
    assert (text, outcome) == (nearby.HERE_SHOWN, ToolOutcome.SUCCEEDED)
    shown = maps[0].shown("지도에 보여 드렸어요.")
    # 좌표는 앱이 이미 알고 있으므로 결과에 넣지 않는다.
    assert shown.places == () and shown.center is None
    assert "37" not in text + maps[0].model_dump_json() + shown.model_dump_json()
    send.assert_not_awaited()


@pytest.mark.parametrize("locate", [None, AsyncMock(return_value=None)])
def test_unknown_position_makes_no_map(send, locate):
    maps = []
    assert here(locate, maps.append) == (nearby.HERE_UNKNOWN, ToolOutcome.FAILED)
    assert not maps


def test_places_around_the_user_replace_the_bare_position():
    station = MapPlace(
        name="가상역",
        latitude=HERE[0],
        longitude=HERE[1],
        url="https://place.map.kakao.com/1",
    )
    bare = nearby.Found(center=None, places=[], here=True)
    around = nearby.Found(center=None, places=[station])
    chosen = nearby.Found(center=None, places=[station], chosen=True)
    nothing = nearby.Found(center=None, places=[])
    # 주변을 찾은 지도에는 앱이 사용자의 위치도 그린다.
    assert bare.merged(around) is around and around.merged(bare) is around
    # 이름으로 고른 장소의 지도에는 사용자의 위치가 없으므로 나중에 부른 것을 따른다.
    assert bare.merged(chosen) is chosen and chosen.merged(bare) is bare
    assert bare.merged(nothing) is bare


def test_a_map_without_places_has_no_center():
    center = MapPoint(name="가상역", latitude=HERE[0], longitude=HERE[1])
    with pytest.raises(ValidationError):
        NearbyMap(center=center, places=())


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


def test_off_without_a_key(client, monkeypatch):
    monkeypatch.delenv("KAKAO_REST_API_KEY", raising=False)
    config = client.get("/config").json()
    assert config["location_requests"] is False
    names = {"find_nearby_places", "show_on_map", "show_current_location"}
    assert not names & {t["name"] for t in config["tools"]}


def begin(client, monkeypatch, *replies, **body):
    model = Script(*replies)
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "근처 카페 알려줘", **body}).json()
    return model, "/runs/" + run["run_id"]


def wait_for_request(client, path):
    for _ in range(300):
        if request := client.get(path).json().get("location_request"):
            return request
        time.sleep(0.01)
    raise AssertionError("위치 요청이 없습니다.")


def test_location_is_requested_once_and_leaves_no_trace(client, send, monkeypatch):
    send.return_value = found(place("가상 카페", 37.2, 127.7))
    model, path = begin(
        client,
        monkeypatch,
        tool("find_nearby_places", query="카페"),
        AIMessage(content="가상 카페가 있어요."),
        location=True,
        can_show_map=True,
    )
    request = wait_for_request(client, path)
    body = {"request_id": request["request_id"], "latitude": HERE[0], "longitude": HERE[1]}
    assert (
        client.post(path + "/location", json=body | {"request_id": str(uuid4())}).status_code == 409
    )
    assert client.post(path + "/location", json=body | {"latitude": 91}).status_code == 422
    half = {k: v for k, v in body.items() if k != "longitude"}
    assert client.post(path + "/location", json=half).status_code == 422
    assert client.post(path + "/location", json=body).status_code == 204
    result = wait_for_run(client, path, "completed")
    assert result["message"] == "가상 카페가 있어요." and "location_request" not in result
    # 지도는 찾은 장소만 알려 준다. 사용자의 위치는 앱이 이미 알고 있다.
    shown = result.pop("nearby_map")
    assert "center" not in shown or shown["center"] is None
    assert [p["name"] for p in shown["places"]] == ["가상 카페"]
    assert "nearby_map" not in client.get(path + "/events").text.split("event: result\n")[0]
    assert client.post(path + "/location", json=body).status_code == 409
    events = client.get(path + "/events").text
    assert events.count("event: location_request\n") == 1
    # 실행 시각의 초가 좌표와 같은 숫자일 수 있어 시각은 빼고 본다.
    timeless = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+", "", events)
    for shown in (timeless, str(model.calls), json.dumps(result)):
        assert "37.12" not in shown and "127.65" not in shown
    assert nearby.HERE_RULES in str(model.calls)
    assert nearby.MAP_RULES in str(model.calls) and nearby.SHOW_RULES in str(model.calls)
    assert nearby.MAP_ANSWER in str(model.calls) and nearby.TEXT_RULES not in str(model.calls)


def test_current_position_is_drawn_by_the_app_and_requested_once(client, send, monkeypatch):
    send.return_value = found()
    model, path = begin(
        client,
        monkeypatch,
        tool("show_current_location"),
        tool("find_nearby_places", query="카페", radius_m=500),
        AIMessage(content="지금 계신 곳을 지도에 표시했어요."),
        location=True,
        can_show_map=True,
    )
    request = wait_for_request(client, path)
    body = {"request_id": request["request_id"], "latitude": HERE[0], "longitude": HERE[1]}
    assert client.post(path + "/location", json=body).status_code == 204
    result = wait_for_run(client, path, "completed")
    assert result["nearby_map"]["places"] == [] and not result["nearby_map"].get("center")
    events = client.get(path + "/events").text
    assert events.count("event: location_request\n") == 1
    timeless = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+", "", events)
    for shown in (timeless, str(model.calls), json.dumps(result)):
        assert "37.12" not in shown and "127.65" not in shown
    assert nearby.HERE_MAP_RULES in str(model.calls) and nearby.HERE_SHOWN in str(model.calls)


def test_position_without_permission_points_to_the_setting(client, send, monkeypatch):
    model, path = begin(
        client,
        monkeypatch,
        tool("show_current_location"),
        AIMessage(content="개인정보 메뉴에서 현재 위치를 켜 주세요."),
        can_show_map=True,
    )
    result = wait_for_run(client, path, "completed")
    assert "nearby_map" not in result and nearby.HERE_UNKNOWN in str(model.calls)
    assert "event: location_request\n" not in client.get(path + "/events").text
    send.assert_not_awaited()


@pytest.mark.parametrize("declined", [True, False])
def test_declined_or_late_location_lets_the_model_ask(client, send, monkeypatch, declined):
    if not declined:
        monkeypatch.setattr(runs, "LOCATION_TTL", timedelta(milliseconds=200))
    model, path = begin(
        client,
        monkeypatch,
        tool("find_nearby_places", query="카페"),
        tool("ask_user", question="어느 지역인가요?", options=[]),
        location=True,
    )
    if declined:
        request = wait_for_request(client, path)
        body = {"request_id": request["request_id"]}
        assert client.post(path + "/location", json=body).status_code == 204
    result = wait_for_run(client, path, "waiting_clarification")
    assert result["clarification"]["preview"]["title"] == "어느 지역인가요?"
    assert nearby.NO_LOCATION in str(model.calls)
    send.assert_not_awaited()


def test_device_without_permission_is_never_asked(client, send, monkeypatch):
    model, path = begin(
        client, monkeypatch, tool("ask_user", question="어느 지역인가요?", options=[])
    )
    wait_for_run(client, path, "waiting_clarification")
    assert nearby.ASK_RULES in str(model.calls) and nearby.HERE_RULES not in str(model.calls)
    assert "location_request" not in client.get(path).json()


def test_chat_that_needs_no_map_gets_none(client, send, monkeypatch):
    _, path = begin(client, monkeypatch, AIMessage(content="푹 쉬세요."), location=True)
    result = wait_for_run(client, path, "completed")
    assert "nearby_map" not in result
    assert "event: location_request\n" not in client.get(path + "/events").text
    send.assert_not_awaited()


def test_shown_place_and_the_search_around_it_share_one_run(client, send, monkeypatch):
    palace = place("가상궁", *HERE, place_url="https://place.map.kakao.com/1")
    pharmacy = place(
        "가상약국", HERE[0] + 0.001, HERE[1], place_url="https://place.map.kakao.com/2"
    )
    send.side_effect = [found(palace), found(palace), found(pharmacy)]
    _, path = begin(
        client,
        monkeypatch,
        tool("show_on_map", places=["가상궁"]),
        tool("find_nearby_places", query="약국", near="가상궁"),
        AIMessage(content="가상궁에서 110m 거리에 가상약국이 있어요."),
        location=True,
        can_show_map=True,
    )
    result = wait_for_run(client, path, "completed")
    assert result["nearby_map"]["center"]["name"] == "가상궁"
    assert [p["name"] for p in result["nearby_map"]["places"]] == ["가상약국"]
    assert "event: location_request\n" not in client.get(path + "/events").text


def test_app_without_a_map_gets_places_as_text(client, send, monkeypatch):
    # iOS와 웹, 이전 Android 앱은 지도를 그리지 못한다. 없는 지도를 보라고 답하지 않는다.
    send.side_effect = [found(place("가상역", *HERE)), found(place("가상 카페", 37.2, 127.7))]
    model, path = begin(
        client,
        monkeypatch,
        tool("find_nearby_places", query="카페", near="가상역"),
        AIMessage(content="가상 카페가 있어요."),
    )
    result = wait_for_run(client, path, "completed")
    assert result["message"] == "가상 카페가 있어요." and "nearby_map" not in result
    asked = str(model.calls)
    assert nearby.TEXT_RULES in asked and nearby.RULES in asked
    assert nearby.MAP_RULES not in asked and nearby.SHOW_RULES not in asked
    assert nearby.HERE_MAP_RULES not in asked and nearby.MAP_ANSWER not in asked


def test_kakao_categories_are_known_codes():
    assert kakao_local.CATEGORIES["카페"] == "CE7"
    assert all(len(code) == 3 for code in kakao_local.CATEGORIES.values())
