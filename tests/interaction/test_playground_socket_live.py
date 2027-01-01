"""실제 Chromium과 로컬 Playground 사이의 7b 연결을 가상 일정으로 확인한다."""

import json
import socket
import threading
import time
from urllib.parse import urlsplit

import pytest
import uvicorn

from .test_playground_ui import browser as browser

pytestmark = pytest.mark.chromium


@pytest.fixture
def playground_url(monkeypatch):
    # 별도 실행 환경의 저장소나 브라우저 워커를 사용하지 않는다.
    for key in (
        "RUNTIME_DATABASE_URL",
        "HEARTS_ACTIVITY_RETENTION_MINUTES",
        "HEARTS_BROWSER",
        "HEARTS_FILES_DIR",
        "HEARTS_FILES_BUCKET",
        "HEARTS_MEMORY",
    ):
        monkeypatch.delenv(key, raising=False)
    config = uvicorn.Config(
        "app.playground:app",
        log_config=None,
        access_log=False,
        proxy_headers=False,
        lifespan="on",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 20
            while thread.is_alive() and not server.started and time.monotonic() < deadline:
                thread.join(0.02)
            assert server.started and thread.is_alive(), "로컬 Playground 시작 실패"
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(5)
            if thread.is_alive():
                server.force_exit = True
                thread.join(3)
            assert not thread.is_alive(), "로컬 Playground 종료 실패"


@pytest.mark.parametrize("start_path", ["/runs", "/runs/read"])
@pytest.mark.parametrize("transport_id", ["wsTransport", "commandTransport", "detailTransport"])
def test_websocket_mock_question_to_result(browser, playground_url, start_path, transport_id):
    from playwright.sync_api import expect

    sockets, sent, received, requests, errors = [], [], [], [], []
    commands = transport_id != "wsTransport"
    details = transport_id == "detailTransport"

    def observe(ws):
        sockets.append(ws.url)
        ws.on("framesent", lambda frame: sent.append(json.loads(frame)))
        ws.on("framereceived", lambda frame: received.append(json.loads(frame)))
        ws.on("socketerror", errors.append)

    with browser.new_context() as context:
        page = context.new_page()
        page.on("websocket", observe)
        page.on("pageerror", errors.append)
        page.on("request", lambda req: requests.append((req.method, urlsplit(req.url).path)))
        page.goto(playground_url)
        page.locator("#connection.ready").wait_for()
        page.locator("#mode").select_option("mock")
        if start_path == "/runs/read":
            page.locator("#readLoop").check()
        transport = page.locator("#" + transport_id)
        transport.check()
        page.locator("#question").fill("일정 알려줘")
        if details:
            page.locator("#send").click()
        else:
            with page.expect_response(
                lambda res: urlsplit(res.url).path.endswith("/timeline")
            ) as first:
                page.locator("#send").click()
            assert first.value.ok and urlsplit(first.value.url).query == "after=0"
        card = page.locator(".clarification-preview")
        card.get_by_role("radio", name="화요일").check()
        expect(page.locator("#status")).to_have_text("답변 대기")
        card.get_by_role("button", name="답변").click()
        expect(page.locator("#status")).to_have_text("완료", timeout=15000)
        expect(page.locator(".answer")).to_contain_text("오전 10시 팀 회의")
        expect(page.locator(".answer-usage")).to_have_count(1)
        expect(page.locator("#steps li.completed").first).to_be_visible()
        expect(transport).to_be_checked()
        expect(page.locator("#transportNotice")).to_be_empty()

    assert not errors
    assert sockets == [playground_url.replace("http:", "ws:") + "/runs/ws"]
    if commands:
        assert [f["type"] for f in received[:3]] == ["hello", "features.accepted", "sync"]
        features = (
            ["playground.commands", "playground.details"] if details else ["playground.commands"]
        )
        assert sent[0] == {"type": "client.features", "features": features}
        assert received[1]["features"] == features
        assert sent[1]["features_id"] == received[1]["features_id"]
        (answer,) = [f for f in sent if f["type"] == "command"]
        assert answer["action"] == "answer" and answer["expected_revision"] == 1
        assert set(answer["data"]) == {"option_id", "question_id"}
        (ack,) = [f for f in received if f["type"] == "ack"]
        assert ack["command_id"] == answer["command_id"] and ack["status"] == "accepted"
        assert ack["run_id"] == answer["run_id"] == sent[1]["run_id"]
        assert ack["sub_id"] == answer["sub_id"] == sent[1]["sub_id"]
        sent.remove(answer)
        del sent[0], received[1]
    assert [f["type"] for f in received[:2]] == ["hello", "sync"]
    assert any(f["type"] == "event" for f in received)
    assert sent[0]["type"] == "subscribe"
    assert all(f["type"] == "applied" for f in sent[1:])
    assert sent[1]["seq"] == 0 and sent[-1]["seq"] > 0
    run = "/runs/" + sent[0]["run_id"]
    assert all(
        (frame["run_id"], frame["sub_id"]) == (sent[0]["run_id"], sent[0]["sub_id"])
        for frame in received[1:] + sent[1:]
    )
    posts = [start_path] if commands else [start_path, run + "/answer"]
    assert [path for method, path in requests if method == "POST"] == posts
    updates = [f for f in received if f["type"] in {"sync", "event"}]
    if details:
        assert [(m, p) for m, p in requests if p.startswith("/runs")] == [("POST", start_path)]
        assert [f["seq"] for f in sent[1:]] == [0, *(f["seq"] for f in updates[1:])]
        assert all(
            f["revision"] == 1 and f["timeline"]["view"]["run_id"] == sent[0]["run_id"]
            for f in updates
        )
        assert updates[0]["view"]["status"] == updates[0]["timeline"]["view"]["status"]
        assert any(f["timeline"]["view"]["status"] == "waiting_clarification" for f in updates)
        assert updates[-1]["kind"] == "result"
        result = updates[-1]["timeline"]["view"]
        assert result["status"] == updates[-1]["data"]["status"] == "completed"
        assert "오전 10시 팀 회의" in result["message"]
        events = [event for f in updates for event in f["timeline"]["events"]]
        sequences = [event["sequence"] for event in events]
        assert sequences == sorted(set(sequences))
        assert events[-1]["event_type"] == "task_completed"
    else:
        assert all("timeline" not in f for f in updates)
        assert requests.count(("GET", run + "/timeline")) >= 2
    assert not any(path.endswith("/events") for _, path in requests)


def test_websocket_reconnects_to_same_question_and_answers_once(browser, playground_url):
    from playwright.sync_api import expect

    connections, requests, errors = [], [], []

    def observe(ws):
        sent, received = [], []
        connections.append((sent, received))
        ws.on("framesent", lambda frame: sent.append(json.loads(frame)))
        ws.on("framereceived", lambda frame: received.append(json.loads(frame)))
        ws.on("socketerror", errors.append)

    with browser.new_context() as context:
        page = context.new_page()
        # 실제 연결을 사용하고 첫 소켓만 시험 도중 닫을 수 있게 보관한다.
        page.add_init_script("""
            window.WebSocket = class extends WebSocket {
                constructor(...args) {
                    super(...args);
                    window.firstSocket ??= this;
                }
            };
        """)
        page.on("websocket", observe)
        page.on("pageerror", errors.append)
        page.on("request", lambda req: requests.append((req.method, urlsplit(req.url).path)))
        page.goto(playground_url)
        page.locator("#connection.ready").wait_for()
        page.locator("#mode").select_option("mock")
        page.locator("#commandTransport").check()
        page.locator("#question").fill("일정 알려줘")
        page.locator("#send").click()
        card = page.locator(".clarification-preview")
        expect(page.locator("#status")).to_have_text("답변 대기")
        expect(page.locator("#send")).to_be_enabled()
        notice = card.locator(".preview-notice").get_attribute("id")
        ((first, _),) = connections
        assert first[2]["type"] == "applied"
        run_id = first[1]["run_id"]
        with page.expect_response(
            lambda res: res.url == f"{playground_url}/runs/{run_id}/timeline?after=0", timeout=15000
        ) as refreshed:
            page.evaluate("window.firstSocket.close(1000)")
        view = refreshed.value.json()["view"]
        question_id = view["clarification"]["question_id"]
        assert view["run_id"] == run_id and notice == "answer-notice-" + question_id
        expect(page.locator("#send")).to_be_enabled()
        expect(card).to_have_count(1)
        expect(card.locator(".preview-notice")).to_have_id(notice)
        card.get_by_role("radio", name="화요일").check()
        card.get_by_role("button", name="답변").click()
        expect(page.locator("#status")).to_have_text("완료", timeout=15000)
        expect(page.locator(".answer")).to_contain_text("오전 10시 팀 회의")
        expect(page.locator("#commandTransport")).to_be_checked()

    assert not errors
    assert len(connections) == 2
    for sent, received in connections:
        assert [f["type"] for f in received[:3]] == ["hello", "features.accepted", "sync"]
        assert [f["type"] for f in sent[:3]] == ["client.features", "subscribe", "applied"]
        assert sent[1]["features_id"] == received[1]["features_id"]
        assert sent[1]["run_id"] == received[2]["run_id"] == run_id
        assert sent[1]["sub_id"] == received[2]["sub_id"] == sent[2]["sub_id"]
        assert "after" not in sent[1] and sent[2]["seq"] == received[2]["through"] == 0
    second, replies = connections[1]
    assert first[1]["sub_id"] != second[1]["sub_id"]
    assert first[1]["features_id"] != second[1]["features_id"]
    (answer,) = [f for f in first + second if f["type"] == "command"]
    assert answer["action"] == "answer" and answer["data"]["question_id"] == question_id
    assert answer["run_id"] == run_id and answer["sub_id"] == second[1]["sub_id"]
    (ack,) = [f for f in replies if f["type"] == "ack"]
    assert ack["command_id"] == answer["command_id"] and ack["status"] == "accepted"
    assert [path for method, path in requests if method == "POST"] == ["/runs"]
    assert not any(path.endswith("/events") for _, path in requests)
