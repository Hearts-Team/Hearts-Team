"""실제 모바일 API와 SDK 요청을 재현한다. 기기와 OpenAI 응답은 합성 자료다."""

import json
from uuid import uuid4

import pytest

from app.runtime import mobile
from tools.phone_lab.mobile_detail import APP, GOAL, ROW, TITLE, DetailTrial

from .api_helpers import issue, shared_client
from .openai_helpers import call, response


def item(key, label, role="text", context=""):
    return dict(
        id=key, label=label, role=role, context=context, actions=["tap"] if role == "button" else []
    )


def row(size):
    price = {300: "6,900원", 500: "7,500원"}[size]
    name = f"딸기 {size}g"
    # 실제 qa는 숫자를 쓴다. 여기서는 순번을 기기 ID로 잘못 써도 드러나게 한다.
    return [
        item(f"name-{size}", name),
        item(f"price-{size}", price),
        item(f"open-{size}", "상세 보기", "button", f"{name} · {price}"),
    ]


def answer(op, number=""):
    return response(
        call(
            "Choice",
            goal_status="met" if op == "done" else "pending",
            op=op,
            target=number,
            direction="",
            text="",
            message="시험 안내" if op in ("done", "handoff") else "",
        )
    )


@pytest.fixture
def lab(proxy, engine, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    sent, replies = api
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
    # 준비용 키 발급은 시험 전용 경로에 포함되지 않는다.
    client = shared_client(proxy)
    client.headers["User-Agent"] = "okhttp/4.12.0"  # Android 앱이 보내는 기본 헤더
    trial = DetailTrial(source="synthetic")
    trial.install(client.app)
    with client:
        yield client, key, sent, replies


def start(lab, *, goal=GOAL):
    client, key, sent, replies = lab
    replies.append(
        response(
            call(
                "RouteChoice",
                device_basis="current",
                kind="device",
                app="테스트 가게",
                goal=goal,
                cart_quantity=None,
                message="",
            )
        )
    )
    route = client.post("/api/runs/mobile-route", headers=key, json={"message": GOAL})
    assert route.raise_for_status().json()["kind"] == "device"
    assert json.loads(sent[-1]["input"][-1]["content"]) == {"message": GOAL}
    headers = key | {"X-Mobile-Token": str(uuid4())}
    session = str(uuid4())
    offer = dict(
        version=1,
        platform="android",
        session_id=session,
        capabilities=["elements", "tap", "scroll", "type"],
        allowed_apps=[APP],
    )
    run = client.post(
        "/api/runs",
        headers=headers,
        json=dict(message=route.json()["goal"], request_id=str(uuid4()), mobile=offer),
    )
    path = "/api/runs/" + run.raise_for_status().json()["run_id"] + "/mobile"

    turn = 0

    def observe(elements, command=None, status="applied"):
        nonlocal turn
        turn += 1
        body = dict(
            kind="observe",
            turn_id=turn,
            intent_rev=1,
            session_id=session,
            screen=dict(app_key=APP, screen_rev=turn, elements=elements),
        )
        if command:
            body["previous"] = dict(command_id=command["command_id"], status=status)
        reply = client.post(path, headers=headers, json=body).raise_for_status().json()
        while reply["kind"] == "wait" and turn < 50:
            turn += 1
            poll = dict(kind="poll", turn_id=turn, intent_rev=1, session_id=session)
            reply = client.post(path, headers=headers, json=poll).raise_for_status().json()
        return reply

    return observe


def events(capsys):
    text = capsys.readouterr().out
    print(text, end="")
    assert all(s not in text for s in ("딸기", "시험 안내", "open-300", "secret-marker", APP))
    return [json.loads(line) for line in text.splitlines() if line.startswith('{"case":')]


@pytest.mark.parametrize("order,number", [((500, 300), "6"), ((300, 500), "3")])
def test_detail_cycle(lab, order, number, capsys):
    _, _, sent, replies = lab
    observe = start(lab)
    # 모델의 첫 선택은 행동이 없는 상품명이다. 거부 후에만 버튼을 고른다.
    replies.extend([answer("tap", "1"), answer("tap", number), answer("done", "1")])
    back = item("back", "뒤로 가기", "button")
    command = observe(row(order[0]) + row(order[1]) + [back])
    assert (command["op"], command["target"]) == ("tap", "open-300")
    model_input = json.loads(sent[-1]["input"][-1]["content"])
    assert model_input["goal"] == GOAL and model_input["previous"] is None
    button = model_input["screen"]["elements"][int(number) - 1]
    assert button["id"] == number and button["context"] == ROW and button["actions"] == ["tap"]
    assert "open-300" not in str(sent) and "방금 고른 동작" in str(sent[-1])
    assert observe([item("title", TITLE, "heading"), back], command)["kind"] == "done"
    after = json.loads(sent[-1]["input"][-1]["content"])
    assert after["previous"]["status"] == "applied"
    assert after["previous"]["args"]["item"]["context"] == ROW
    assert after["screen"]["elements"][0]["label"] == TITLE
    log = events(capsys)
    assert [e["number"] for e in log if e["stage"] == "choice"] == [1, int(number), 1]
    assert [e["goal_status"] for e in log if e["stage"] == "choice"] == [
        "pending",
        "pending",
        "met",
    ]
    inputs = [e for e in log if e["stage"] == "input"]
    assert inputs and all(e["task_skill"] == "search/lookup" and not e["app_guide"] for e in inputs)
    assert [e["index"] for e in log if e["stage"] == "rejected"] == [1]
    assert [e["command_id"] for e in log if e["stage"] == "command"] == [command["command_id"]]
    assert [e["receipt_matches"] for e in log if e["stage"] == "observe"] == [None, True]
    assert [e["title_matches"] for e in log if e["stage"] == "evidence"] == [True]
    assert len({e["trial_id"] for e in log}) == 1 and log[0]["run_id"] is None
    assert [e["attempt"] for e in log if e["stage"] == "llm"] == [1, 1, 1, 1]
    assert log[-1]["kind"] == "done" and log[-1]["source"] == "synthetic"


def test_back_is_visible_but_not_an_authorized_detail_command(lab, capsys):
    _, _, sent, replies = lab
    observe = start(lab)
    replies.append(answer("tap", "7"))
    screen = row(500) + row(300) + [item("back", "뒤로 가기", "button")]
    assert observe(screen)["kind"] == "handoff"
    elements = json.loads(sent[-1]["input"][-1]["content"])["screen"]["elements"]
    assert elements[-1]["label"] == "뒤로 가기"
    log = events(capsys)
    assert any(e.get("reason") == "outside_consent" for e in log)
    assert not any(e["stage"] == "command" for e in log)


@pytest.mark.parametrize("op,number,blocked", [("handoff", "", False), ("tap", "3", True)])
def test_missing_target(lab, op, number, blocked, capsys):
    _, _, sent, replies = lab
    observe = start(lab)
    replies.append(answer(op, number))
    assert observe(row(500))["kind"] == "handoff"
    log = events(capsys)
    assert len(sent) == 2 and not any(e["stage"] == "command" for e in log)
    assert any(e.get("reason") == "outside_consent" for e in log) == blocked


@pytest.mark.parametrize(
    "status,title,matches",
    [
        ("applied", "딸기 500g 상세 정보", False),
        ("discarded", TITLE, False),
        ("applied", TITLE, True),
    ],
)
def test_evidence_and_behavior_are_separate(lab, status, title, matches, capsys):
    _, _, _, replies = lab
    observe = start(lab)
    replies.extend([answer("tap", "6"), answer("done", "1")])
    command = observe(row(500) + row(300))
    assert observe([item("title", title, "heading")], command, status)["kind"] == "done"
    log = events(capsys)
    # 같은 실행의 증거가 온전해도 잘못된 상세 제목 또는 폐기된 명령은 행동 성공이 아니다.
    assert len({e["run_id"] for e in log if e["run_id"]}) == 1
    first, after = [e for e in log if e["stage"] == "observe"]
    initial, follow_up = [e for e in log if e["stage"] == "input"]
    tap, done = [e for e in log if e["stage"] == "choice"]
    (issued,) = [e for e in log if e["stage"] == "command"]
    (evidence,) = [e for e in log if e["stage"] == "evidence"]
    assert first["items"] == initial["items"] and initial["previous"] is None
    assert [i[3] for i in initial["items"] if "tap" in i[4]] == ["row_500", "row_300"]
    assert (tap["op"], tap["number"], issued["index"], command["target"]) == (
        "tap",
        6,
        6,
        "open-300",
    )
    assert issued["command_id"] == command["command_id"] and after["receipt_matches"]
    assert after["comparison"] == "changed" and after["items"] == follow_up["items"]
    assert (follow_up["previous"], follow_up["op"], follow_up["row"]) == (status, "tap", "row_300")
    assert (done["op"], done["number"], evidence["index"]) == ("done", 1, 1)
    assert (evidence["applied"] and evidence["title_matches"]) == matches


@pytest.mark.parametrize("status", ["applied", "unknown"])
def test_same_screen_is_new_but_not_completion(lab, status, capsys, monkeypatch):
    _, _, sent, replies = lab
    observe = start(lab)
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 0)
    replies.extend([answer("tap", "6"), answer("done", "4"), answer("handoff")])
    items = row(500) + row(300)
    command = observe(items)
    assert observe(items, command, status)["kind"] == "handoff"
    log = events(capsys)
    assert [e["comparison"] for e in log if e["stage"] == "observe"] == ["first", "same"]
    assert any(e.get("request") == "poll" for e in log)
    assert len(sent) == (4 if status == "applied" else 2)
    if status == "applied":
        assert json.loads(sent[2]["input"][-1]["content"])["screen"]["elements"][5]["actions"] == []


@pytest.mark.parametrize(
    "goal", ["딸기 300g 상세 화면만 열어 줘", "테스트 가게에서 딸기 300g 상세 화면만 열어줘."]
)
def test_same_goal_is_delivered_unchanged(lab, goal, capsys):
    _, _, sent, replies = lab
    observe = start(lab, goal=goal)
    replies.append(answer("handoff"))
    assert observe(row(500))["kind"] == "handoff"
    assert json.loads(sent[-1]["input"][-1]["content"])["goal"] == goal
    assert [e["goal_form"] for e in events(capsys) if e["stage"] in ("route", "input")] == [
        "equivalent",
        "equivalent",
    ]


@pytest.mark.parametrize(
    "app,goal,quantity,expected",
    [
        ("다른 가게", GOAL, None, (False, "exact", True)),
        ("테스트 가게 앱", "딸기 300g 상세 화면만 열어 줘", None, (False, "equivalent", True)),
        ("테스트 가게", "딸기 500g 상세 화면만 열어 줘", None, (True, "other", True)),
        ("테스트 가게", GOAL, 1, (True, "exact", False)),
        ("테스트 가게", GOAL + " 그리고 담아 줘", None, (True, "other", True)),
    ],
)
def test_pre_run_rejection_distinguishes_each_gate(lab, app, goal, quantity, expected, capsys):
    client, key, sent, replies = lab
    replies.append(
        response(
            call(
                "RouteChoice",
                device_basis="current",
                kind="device",
                app=app,
                goal=goal,
                cart_quantity=quantity,
                message="",
            )
        )
    )
    reply = client.post("/api/runs/mobile-route", headers=key, json={"message": GOAL})
    assert reply.status_code == 200 and len(sent) == 1
    assert reply.json()["kind"] == "clarify" and not reply.json()["app"]
    choice, route, blocked, http = events(capsys)[-4:]
    assert choice["stage"] == "route_choice" and choice["kind"] == "device"
    assert route["stage"] == "route" and route["run_id"] is None and not route["allowed"]
    assert (route["app_matches"], route["goal_form"], route["no_cart"]) == expected
    assert route["app_with_suffix"] == (app == "테스트 가게 앱")
    assert blocked["reason"] == "route_outside_consent" and blocked["response"] == "clarify"
    assert (http["stage"], http["endpoint"], http["status"]) == ("http", "route", 200)


def test_failed_classification_cannot_start_a_paid_chat(lab, capsys):
    client, key, sent, replies = lab
    replies.append(
        response(
            call(
                "RouteChoice",
                device_basis="current",
                kind="device",
                app="",
                goal=GOAL,
                cart_quantity=None,
                message="",
            )
        )
    )
    reply = client.post("/api/runs/mobile-route", headers=key, json={"message": GOAL})
    assert reply.status_code == 503 and len(sent) == 1
    # Android는 분류 503 뒤에 동일한 요청으로 일반 채팅을 시도한다.
    fallback = client.post(
        "/api/runs", headers=key, json={"message": GOAL, "request_id": str(uuid4())}
    )
    assert fallback.status_code == 403 and len(sent) == 1
    http, blocked = events(capsys)[-2:]
    assert (http["stage"], http["endpoint"], http["status"]) == ("http", "route", 503)
    assert (blocked["stage"], blocked["reason"], blocked["status"]) == (
        "blocked",
        "chat_not_allowed",
        403,
    )


def test_expired_login_is_not_a_blocked_chat(lab, capsys):
    client, _, sent, _ = lab
    response = client.post(
        "/api/runs/mobile-route", headers={"X-API-Key": "secret-marker"}, json={"message": GOAL}
    )
    assert response.status_code == 401 and not sent
    (http,) = events(capsys)
    assert (http["stage"], http["endpoint"], http["status"]) == ("http", "route", 401)


def test_unapproved_input_never_reaches_transport(lab, capsys):
    client, key, sent, _ = lab
    assert client.post("/api/runs", headers=key, json={"message": GOAL}).status_code == 403
    path = "/api/runs/mobile-route"
    assert client.post(path, headers=key, json={"message": "secret-marker"}).status_code == 503
    assert not sent
    observe = start(lab)
    assert client.post(path, headers=key, json={"message": GOAL}).status_code == 503
    assert observe([item("hidden", "secret-marker")])["kind"] == "handoff"
    assert len(sent) == 1
    assert any(e.get("reason") == "outside_fixture" for e in events(capsys))
