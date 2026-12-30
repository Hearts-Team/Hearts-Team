"""실기기 대조 출력이 실제 전송 값을 쓰고 화면 원문을 내보내지 않는지 합성 자료로 확인한다."""

import json
from uuid import uuid4

import pytest

from app.contracts.mobile_use import Element
from app.core import gateway
from app.core.logging import observers
from app.runtime import mobile
from tools.phone_lab.mobile_trace import Trace, compare

from .api_helpers import issue, shared_client
from .openai_helpers import call, response

GOAL = "가상마켓에서 우유 가격만 확인해 줘"


def item(key, label, role="text", context=None):
    actions = ["tap"] if role == "button" else []
    return dict(id=key, label=label, role=role, context=context, actions=actions)


def answer(op, number="", message="", direction=""):
    return response(
        call(
            "Choice",
            goal_status="met" if op == "done" else "pending",
            op=op,
            target=number,
            direction=direction,
            text="",
            message=message,
        )
    )


@pytest.fixture
def lab(proxy, engine, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    monkeypatch.setattr(gateway, "build", gateway.build)
    before = list(observers)
    client = shared_client(proxy)
    client.headers["User-Agent"] = "okhttp/4.12.0"  # Android 앱이 보내는 기본 헤더
    Trace(["우유", "Cart"]).install(client.app)
    with client:
        yield client, {"X-API-Key": issue(client)["api_key"]}, *api
    observers[:] = before


def test_trace_links_one_run_without_screen_text(lab, capsys):
    client, key, sent, replies = lab
    route = dict(
        device_basis="current", kind="device", app="가상마켓", cart_quantity=None, message=""
    )
    replies.append(response(call("RouteChoice", goal=GOAL, **route)))
    path = "/api/runs/mobile-route"
    client.post(path, headers=key, json={"message": GOAL}).raise_for_status()
    headers = key | {"X-Mobile-Token": str(uuid4())}
    session = str(uuid4())
    offer = dict(
        version=1,
        platform="android",
        session_id=session,
        capabilities=["elements", "tap", "scroll", "type"],
        allowed_apps=["app.example.market"],
    )
    body = dict(message=GOAL, request_id=str(uuid4()), mobile=offer)
    run = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()["run_id"]

    def observe(turn, elements, command=None):
        screen = dict(app_key="app.example.market", screen_rev=turn, elements=elements)
        data = dict(kind="observe", turn_id=turn, intent_rev=1, session_id=session, screen=screen)
        if command:
            data["previous"] = dict(command_id=command["command_id"], status="applied")
        reply = client.post(f"/api/runs/{run}/mobile", headers=headers, json=data)
        return reply.raise_for_status().json()

    # 첫 선택은 누를 수 없는 글이다. 거절된 뒤 다시 보낸 요청도 따로 보여야 한다.
    replies += [
        answer("tap", "1"),
        answer("tap", "2"),
        answer("done", "1", "우유는 비밀가격이에요."),
    ]
    command = observe(
        1,
        [
            item("a", "비밀주소"),
            item("b", "우유 보기", "button"),
            item("c", "CART", "button", "우유"),
        ],
    )
    assert command["target"] == "b"
    assert observe(2, [item("d", "우유 1L"), item("e", "비밀가격")], command)["kind"] == "done"

    text = capsys.readouterr().out
    assert "비밀" not in text and "보기" not in text and GOAL not in text
    log = [json.loads(line) for line in text.splitlines() if line.startswith('{"t"')]
    by = {}
    for event in log:
        by.setdefault(event["stage"], []).append(event)
    assert by["route"][0]["goal_exact"] and by["route"][0]["app_in_message"]
    assert by["start"][0]["goal_from_route"] and by["start"][0]["app"] == "app.example.market"
    assert [e["words"] for e in by["observe"]] == [
        {"우유": ["2", "3c"], "Cart": ["3"]},
        {"우유": ["1-"]},
    ]
    assert [(e["same_text"], e["retry"], e["previous"]) for e in by["input"]] == [
        (True, False, None),
        (True, True, None),
        (True, False, "applied"),
    ]
    assert {e["task_skill"] for e in by["input"]} == {"shopping/compare"}
    assert [(e["op"], e["number"], e["label"]) for e in by["choice"]] == [
        ("tap", "1", []),
        ("tap", "2", ["우유"]),
        ("done", "1", ["우유"]),
    ]
    assert len(by["rejected"]) == 1 and by["command"][0]["number"] == 2
    assert by["observe"][1]["receipt_matches"] and by["observe"][1]["page"] == "changed"
    assert (by["end"][0]["status"], by["end"][0]["by"]) == ("completed", "model")
    assert by["end"][0]["message"] == ["우유"] and by["end"][0]["model_calls"] == 3
    # 같은 호출의 전송, 선택과 비용이 이어진다.
    calls = [e["call"] for e in by["input"]]
    assert len(set(calls)) == 3 and calls == [e["call"] for e in by["choice"]]
    assert calls == [e["call"] for e in by["llm"] if e["run"] == run[:8]]
    assert len({e["run"] for e in log if e["stage"] not in ("route", "start", "llm")}) == 1
    assert len(sent) == 4


def test_screen_text_in_the_number_or_direction_is_not_printed(lab, capsys):
    """모델이 번호나 방향 자리에 화면 글을 적어도 원문 대신 잘못된 값이라는 표시만 남긴다."""
    client, key, _, replies = lab
    offer = dict(
        version=1,
        platform="android",
        session_id=str(uuid4()),
        capabilities=["elements", "tap", "scroll"],
        allowed_apps=["app.example.market"],
    )
    headers = key | {"X-Mobile-Token": str(uuid4())}
    body = dict(message=GOAL, request_id=str(uuid4()), mobile=offer)
    run = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()["run_id"]
    replies += [
        answer("tap", "1 (비밀주소)"),
        answer("scroll", direction="비밀주소 쪽으로"),
        answer("scroll", direction="down"),
    ]
    screen = dict(app_key="app.example.market", screen_rev=1, elements=[item("a", "비밀주소")])
    data = dict(
        kind="observe", turn_id=1, intent_rev=1, session_id=offer["session_id"], screen=screen
    )
    client.post(f"/api/runs/{run}/mobile", headers=headers, json=data).raise_for_status()
    text = capsys.readouterr().out
    assert "비밀" not in text
    log = [json.loads(line) for line in text.splitlines() if line.startswith('{"t"')]
    assert [(e["number"], e["direction"]) for e in log if e["stage"] == "choice"] == [
        ("invalid", None),
        (None, "invalid"),
        (None, "down"),
    ]


def test_compare_separates_missing_text_from_removed_actions():
    seen = [Element(**item("a", "하나", "button")), Element(**item("b", "둘", "button"))]
    wire = [e.model_dump(exclude_none=True) for e in seen]
    assert compare(seen, wire) == {"same_text": True, "actions_removed": []}
    blocked = [wire[0], wire[1] | {"actions": []}]
    assert compare(seen, blocked) == {"same_text": True, "actions_removed": [2]}
    assert not compare(seen, wire[1:])["same_text"]


def test_compare_guide_changes_only_that_guide(monkeypatch):
    from types import SimpleNamespace

    from app.contracts.mobile_use import Screen
    from app.interaction import mobile_guides

    monkeypatch.setattr(mobile_guides, "app_guide", mobile_guides.app_guide)
    monkeypatch.setattr(gateway, "build", gateway.build)
    before = list(observers)
    trace = Trace([], "product/add")
    trace.install(SimpleNamespace(state=SimpleNamespace()))
    observers[:] = before
    shown = Screen(
        app_key="com.sampleapp",
        screen_rev=1,
        elements=[
            Element(**item("a", "가상 메뉴", "search")),
            Element(**item("b", "담기", "button")),
        ],
    )
    found = {}
    for trace.arm in ("A", "B"):
        found[trace.arm] = mobile_guides.app_guide(shown, "shopping/cart")["id"]
    # A에서는 뺀 안내 대신 원래 다음 순서였던 안내를 준다.
    assert found == {"A": "product/list", "B": "product/add"}
