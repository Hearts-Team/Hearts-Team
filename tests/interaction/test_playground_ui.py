"""실제 Chromium에서 Playground의 카드와 링크를 검증한다. API와 이벤트는 모두 가상이다."""

from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import pytest

from app.contracts import ApprovalField, ApprovalInput, ApprovalPreview

WEB = Path(__file__).resolve().parents[2] / "app" / "web"
pytestmark = pytest.mark.chromium


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def playground(browser):
    view = {"run_id": "r1", "status": "running"}
    decisions = []
    errors = []

    def respond(route):
        path = urlsplit(route.request.url).path.removeprefix("/admin")
        if path in {"/", "/style.css", "/playground.js", "/heart.svg", "/mascot.svg"}:
            route.fulfill(path=WEB / (path[1:] or "index.html"))
        elif path == "/config":
            route.fulfill(
                json={"default_mode": "mock", "openai_model": "gpt-6-luna", "openai_auto": True}
            )
        elif path in {"/runs", "/runs/r1"}:
            route.fulfill(json=view)
        elif path == "/runs/r1/answer":
            decisions.append(route.request.post_data_json)
            view.update(
                status="running",
                clarification=None,
                progress_preview={"stage": "resuming", "title": "재개 중"},
            )
            route.fulfill(json=view)
        elif path == "/runs/r1/decision":
            decision = route.request.post_data_json
            decisions.append(decision)
            approval = view["approval"]
            approval["status"] = "approved" if decision["approve"] else "rejected"
            approval["action"]["arguments"].update(decision.get("edits", {}))
            view.update(
                status="running", progress_preview={"stage": "resuming", "title": "재개 중"}
            )
            route.fulfill(json=view)
        else:
            route.abort()

    # 브라우저는 함께 쓰지만 저장소와 쿠키는 시험마다 새 컨텍스트에 둔다.
    with browser.new_context(viewport={"width": 390, "height": 844}) as context:
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", respond)
        # 테스트가 지정한 순서대로만 이벤트를 보낸다. 실제 서버나 외부 링크에 접속하지 않는다.
        page.add_init_script("""
            window.subscriptions = [];
            window.EventSource = class extends EventTarget {
              constructor(url) { super(); window.subscriptions.push(url); window.stream = this; }
              close() { if (window.stream === this) window.stream = null; }
              send(name, value) {
                const event = new MessageEvent(name, {data: JSON.stringify(value)});
                if (name === 'message') this.onmessage(event);
                else this.dispatchEvent(event);
              }
            }
        """)
        page.goto("https://playground.example.invalid/")
        page.locator("#connection.ready").wait_for()
        yield page, view, decisions
    assert not errors


def start(page, message):
    page.locator("#question").fill(message)
    page.locator("#send").click()
    page.wait_for_function("() => !!window.stream")


def emit(page, event, data):
    page.evaluate("([name, value]) => stream.send(name, value)", [event, data])


def reload_playground(page):
    page.reload()
    page.locator("#connection.ready").wait_for()


def enable_queue(page, **options):
    config = {
        "default_mode": "mock",
        "openai_model": "gpt-6-luna",
        "bedrock_model": "test",
        "runtime_7a": True,
        **options,
    }
    page.route("**/config", lambda route: route.fulfill(json=config))


@pytest.fixture
def websocket(playground):
    page, view, decisions = playground
    view["mode"] = "mock"
    events, requests = [], []

    def timeline(route):
        after = int(urlsplit(route.request.url).query.removeprefix("after="))
        route.fulfill(json={"view": view, "events": [e for e in events if e["sequence"] > after]})

    def track(request):
        path = request.url.removeprefix("https://playground.example.invalid")
        if "/runs" in path:
            requests.append((request.method, path))

    page.on("request", track)
    page.route("**/runs/read", lambda route: route.fulfill(json=view))
    page.route("**/runs/r1/timeline**", timeline)
    page.add_init_script("""
        window.sockets = [];
        window.WebSocket = class {
          constructor(url, protocol) {
            this.url = String(url);
            this.protocol = protocol;
            this.sent = [];
            window.socket = this;
            window.sockets.push(this);
          }
          send(data) {
            if (this.closed) throw new Error('closed');
            this.sent.push(JSON.parse(data));
          }
          close() { this.closed = true; }
          receive(frame) { this.onmessage(new MessageEvent('message', {data:JSON.stringify(frame)})); }
        };
    """)
    reload_playground(page)
    return page, view, decisions, events, requests


def start_socket(page, *, commands=False, details=False):
    if details:
        page.get_by_role("radio", name="7b · 상세 수신").check()
    else:
        page.locator("#commandTransport" if commands else "#wsTransport").check()
    page.locator("#question").fill("일정 알려줘")
    page.locator("#send").click()


def socket_greeting(page, base=""):
    page.wait_for_function("() => !!window.socket")
    assert page.evaluate("[socket.url, socket.protocol, socket.sent]") == [
        f"wss://playground.example.invalid{base}/runs/ws",
        "hearts.v1",
        [],
    ]
    page.evaluate("""socket.receive({
        type:'hello', connection_id:'c', features:['playground.timeline'], feature_negotiation:true,
        limits:{subscriptions:1, unapplied_per_run:64},
    })""")


def socket_hello(page, base="", *, commands=False, details=False):
    socket_greeting(page, base)
    accepted = {}
    if commands or details:
        features = ["playground.commands"]
        if details:
            features.append("playground.details")
        assert page.evaluate("socket.sent") == [{"type": "client.features", "features": features}]
        accepted = {"features_id": "f1"}
        page.evaluate(
            "features => socket.receive({type:'features.accepted', features, features_id:'f1'})",
            features,
        )
    message = page.evaluate("socket.sent.at(-1)")
    subscription = {"run_id": "r1", "sub_id": message["sub_id"]}
    assert message["sub_id"] and message == {"type": "subscribe", **subscription, **accepted}
    assert len(page.evaluate("socket.sent")) == 1 + int(commands or details)
    return subscription


def socket_frame(subscription, view, seq=0, kind=None, *, revision=None, events=None):
    status = {"status": view["status"]}
    if not seq:
        frame = {"type": "sync", "mode": "snapshot", "view_id": "v", "through": 0, "view": status}
    else:
        if kind == "agent":
            data = status
        elif kind == "result":
            data = {
                **status,
                "result_status": "available",
                "result_id": view["run_id"],
                "result_version": 1,
            }
        else:
            key = "question_id" if kind == "clarification" else "approval_id"
            data = {field: view[kind][field] for field in (key, "expires_at")}
        frame = {"type": "event", "seq": seq, "kind": kind, "data": data}
    if events is not None:
        frame["timeline"] = {"view": view, "events": events}
        revision = 1 if revision is None else revision
    return {**subscription, **frame, "revision": revision or seq + 1}


def apply_frame(page, subscription, view, seq=0, kind=None, *, revision=None, events=None):
    frame = socket_frame(subscription, view, seq, kind, revision=revision, events=events)
    page.evaluate("frame => socket.receive(frame)", frame)
    page.wait_for_function("n => socket.sent.at(-1).seq === n", arg=seq)
    assert page.evaluate("socket.sent.at(-1)") == {"type": "applied", **subscription, "seq": seq}


@pytest.mark.parametrize(("base", "read"), [("", False), ("/admin", True)])
def test_websocket_hydrates_trace_resumes_and_answers_once(websocket, base, read):
    from playwright.sync_api import expect

    page, view, answers, events, requests = websocket
    if base:
        page.goto(page.url + "admin/")
        page.locator("#connection.ready").wait_for()
    expect(page.locator("#sseTransport")).to_be_checked()
    view["progress_preview"] = {"stage": "preparing", "title": "준비 중"}
    if read:
        view["agent_loop"] = "7c"
        page.locator("#readLoop").check()
    with page.expect_request("**/runs/read" if read else "**/runs") as start_request:
        start_socket(page)
    body = start_request.value.post_data_json
    assert set(body) == {"message", "mode", "request_id"} and UUID(body["request_id"]).version == 4
    sub = socket_hello(page, base)
    expect(page.locator("#sseTransport")).to_be_disabled()
    # 추적 번호는 WS 알림의 순번이나 배열 길이와 다를 수 있다.
    events.extend(
        [
            {"event_type": "task_started", "sequence": 1},
            {"event_type": "model_started", "sequence": 3, "call_index": 1},
        ]
    )
    view["search"] = {"status": "searching", "acknowledgement": "찾고 있어요"}
    apply_frame(page, sub, view)
    expect(page.locator(".search-state")).to_have_text("찾고 있어요")
    expect(page.locator("#steps li")).to_have_count(2)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, sub, view, 1, "clarification")
    expect(page.locator(".clarification-preview")).to_have_count(1)
    assert page.evaluate("({...localStorage})") == {"hearts-run" + base: "r1"}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    reload_playground(page)
    resumed = socket_hello(page, base)
    assert resumed != sub
    expect(page.locator("#wsTransport")).to_be_checked()
    expect(page.locator("#wsTransport")).to_be_disabled()
    expect(page.locator("#readLoop" if read else "#defaultLoop")).to_be_checked()
    apply_frame(page, resumed, view)
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("월요일")
    card.get_by_role("button", name="답변").click()
    expect(card).to_have_count(0)
    assert answers == [{"question_id": "q1", "text": "월요일"}]
    events.extend(
        [
            {"event_type": "model_completed", "sequence": 4, "call_index": 1},
            {"event_type": "task_completed", "sequence": 5},
        ]
    )
    view.update(
        status="completed",
        message="월요일 회의",
        progress_preview=None,
        summary={"model_calls": 1, "tool_calls": 0, "duration_ms": 25},
        sources=[{"title": "자료", "url": "https://source.invalid/"}],
    )
    apply_frame(page, resumed, view, 1, "result")
    expect(page.locator(".answer")).to_contain_text("월요일 회의")
    expect(page.locator(".answer-usage")).to_contain_text("25 ms")
    expect(page.locator(".sources a")).to_have_count(1)
    expect(page.locator(".search-state")).to_have_count(0)
    expect(page.locator("#steps li.completed")).to_have_count(2)
    expect(page.locator("#sseTransport")).to_be_enabled()
    assert page.evaluate("socket.closed && subscriptions.length === 0")
    assert page.evaluate("({...sessionStorage, ...localStorage})") == {}
    run = base + "/runs/r1"
    assert requests == [
        ("POST", base + ("/runs/read" if read else "/runs")),
        ("GET", run + "/timeline?after=0"),
        ("GET", run + "/timeline?after=3"),
        ("GET", run),
        ("GET", run + "/timeline?after=0"),
        ("POST", run + "/answer"),
        ("GET", run + "/timeline?after=3"),
    ]
    reload_playground(page)
    expect(page.locator("#sseTransport")).to_be_checked()
    assert page.evaluate("!window.socket")


def sent_command(page, sub, action, data):
    command = page.evaluate("socket.sent.at(-1)")
    command_id = command.pop("command_id")
    assert UUID(command_id).version == 4
    assert command == {
        **sub,
        "type": "command",
        "action": action,
        "data": data,
        "expected_revision": 1,
    }
    return {**sub, "command_id": command_id}


def test_websocket_details_restore_and_apply_each_view_before_confirming(websocket):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    enable_queue(page)
    page.goto(page.url + "admin/")
    page.locator("#connection.ready").wait_for()
    expect(page.locator("#sseTransport")).to_be_checked()
    transport = page.locator("#detailTransport")
    expect(transport).to_have_value("7b-details")
    page.locator("#mode").select_option("openai")
    page.locator("#queueRuntime").check()
    page.locator("#readLoop").check()
    page.locator("#llmGateway").select_option("hybrid")
    options = {"runtime": "7a", "agent_loop": "7c", "llm_gateway": "hybrid", "mode": "openai"}
    view.update(options)
    page.route("**/admin/runs/queue", lambda route: route.fulfill(json=view))
    with page.expect_request("**/admin/runs/queue") as request:
        start_socket(page, details=True)
    body = request.value.post_data_json
    assert UUID(body.pop("request_id")).version == 4
    assert body == {**options, "message": "일정 알려줘"}
    first = socket_hello(page, "/admin", details=True)
    expect(page.locator("#send")).to_be_disabled()
    trace = [{"run_id": "r1", "event_type": "task_started", "sequence": 1}]
    apply_frame(page, first, view, events=trace)
    assert page.evaluate("({...sessionStorage})") == {
        "hearts-run/admin": "r1",
        "hearts-run-transport/admin": "7b-details",
    }
    reload_playground(page)
    sub = socket_hello(page, "/admin", details=True)
    assert sub != first
    expect(transport).to_be_checked()
    expect(transport).to_be_disabled()
    expect(page.locator("#queueRuntime")).to_be_checked()
    expect(page.locator("#readLoop")).to_be_checked()
    expect(page.locator("#llmGateway")).to_have_value("hybrid")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("input[name=transport] + span").evaluate_all("""labels =>
        labels.length === 4 && labels.every(label => {
            const box = label.getBoundingClientRect();
            return box.left >= 0 && box.right <= innerWidth && label.scrollWidth <= label.clientWidth;
        })""")

    # applied를 내보내는 바로 그 시점의 화면을 확인한다.
    page.evaluate("""() => {
        const send = socket.send.bind(socket);
        socket.displayed = [];
        socket.send = data => {
            if (JSON.parse(data).type === 'applied') socket.displayed.push([
                document.querySelector('#status').textContent,
                document.querySelectorAll('#steps li').length,
                document.querySelectorAll('.clarification-preview').length,
                document.querySelector('.answer.completed')?.textContent ?? '',
            ]);
            send(data);
        };
    }""")
    apply_frame(page, sub, view, events=trace)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    # 공개 추적 번호는 구독 순번과 다르고 연속적이지 않을 수 있다.
    model = {"run_id": "r1", "call_index": 1}
    apply_frame(
        page,
        sub,
        view,
        1,
        "clarification",
        events=[{**model, "event_type": "model_started", "sequence": 3}],
    )
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("월요일")
    card.get_by_role("button", name="답변").click()
    answer = sent_command(page, sub, "answer", {"question_id": "q1", "text": "월요일"})
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", answer)
    view.update(
        status="running",
        clarification=None,
        search={"status": "searching", "acknowledgement": "찾고 있어요"},
    )
    apply_frame(page, sub, view, 2, "agent", events=[])
    expect(page.locator(".search-state")).to_have_text("찾고 있어요")
    view.update(status="completed", message="확인 완료", search=None)
    apply_frame(
        page,
        sub,
        view,
        3,
        "result",
        events=[
            {**model, "event_type": "model_completed", "sequence": 4},
            {"run_id": "r1", "event_type": "task_completed", "sequence": 5},
        ],
    )
    assert page.evaluate("socket.displayed") == [
        ["실행 중", 1, 0, ""],
        ["답변 대기", 2, 1, ""],
        ["실행 중", 2, 0, ""],
        ["완료", 3, 0, "확인 완료"],
    ]
    expect(page.locator("#steps li.completed")).to_have_count(2)
    expect(transport).to_be_enabled()
    assert page.evaluate("socket.closed && !subscriptions.length && !sessionStorage.length")
    assert requests == [("POST", "/admin/runs/queue"), ("GET", "/admin/runs/r1")]


def test_websocket_commands_restore_and_look_up_answer_without_resending(websocket):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.goto(page.url + "admin/")
    page.locator("#connection.ready").wait_for()
    view.update(mode="openai", llm_gateway="hybrid", agent_loop="7c")
    page.route("**/runs/gateway", lambda route: route.fulfill(json=view))
    page.locator("#mode").select_option("openai")
    page.locator("#readLoop").check()
    page.locator("#llmGateway").select_option("hybrid")
    start_socket(page, commands=True)
    first = socket_hello(page, "/admin", commands=True)
    expect(page.locator("#send")).to_be_disabled()
    apply_frame(page, first, view)
    reload_playground(page)
    sub = socket_hello(page, "/admin", commands=True)
    assert sub != first
    expect(page.locator("#commandTransport")).to_be_checked()
    expect(page.locator("#commandTransport")).to_be_disabled()
    expect(page.locator("#llmGateway")).to_have_value("hybrid")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    apply_frame(page, sub, view)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, sub, view, 1, "clarification", revision=1)
    page.clock.install()
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("월요일")
    card.get_by_role("button", name="답변").click()
    ids = sent_command(page, sub, "answer", {"question_id": "q1", "text": "월요일"})
    page.clock.fast_forward(11000)
    assert page.evaluate("socket.sent.at(-1)") == {**ids, "type": "command.status"}
    assert page.evaluate("({...sessionStorage})") == {
        "hearts-run/admin": "r1",
        "hearts-run-transport/admin": "7b-commands",
    }
    view.update(status="running", clarification=None)
    with page.expect_response("**/admin/runs/r1"):
        page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", ids)
    expect(card).to_have_count(0)
    view.update(status="completed", message="확인 완료")
    apply_frame(page, sub, view, 2, "result", revision=1)
    expect(page.locator(".answer")).to_have_text("확인 완료")
    assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 1
    assert page.evaluate("socket.closed && !subscriptions.length && !sessionStorage.length")
    assert [p for method, p in requests if method == "POST"] == ["/admin/runs/gateway"]


@pytest.mark.parametrize("details", [False, True])
def test_websocket_command_error_allows_manual_correction_and_late_ack_keeps_new_question(
    websocket, details
):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    start_socket(page, commands=True, details=details)
    sub = socket_hello(page, commands=True, details=details)
    events = [] if details else None
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, sub, view, events=events)
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("잘못된 입력")
    card.get_by_role("button", name="답변").click()
    first = sent_command(page, sub, "answer", {"question_id": "q1", "text": "잘못된 입력"})
    page.evaluate(
        "ids => socket.receive({...ids,type:'error',code:'invalid_input',retryable:false})", first
    )
    expect(card).to_contain_text("입력 내용을 확인")
    card.get_by_label("추가 질문 답변").fill("화요일")
    card.get_by_role("button", name="답변").click()
    second = sent_command(page, sub, "answer", {"question_id": "q1", "text": "화요일"})
    assert second != first
    view["clarification"]["question_id"] = "q2"
    view["clarification"]["preview"]["title"] = "어느 시간인가요?"
    apply_frame(page, sub, view, 1, "clarification", revision=1, events=events)
    card.get_by_label("추가 질문 답변").fill("오후")
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", second)
    expect(card.get_by_label("추가 질문 답변")).to_have_value("오후")
    assert [p for method, p in requests if method == "POST"] == ["/runs"]
    assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 2


@pytest.mark.parametrize("intent", ["approve", "approve_with_edits", "reject"])
@pytest.mark.parametrize("details", [False, True])
def test_websocket_commands_decide_and_cancel_once(websocket, intent, details):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    start_socket(page, commands=True, details=details)
    sub = socket_hello(page, commands=True, details=details)
    edit = intent == "approve_with_edits"
    approved = intent != "reject"
    view.update(
        status="waiting_approval",
        approval={
            "approval_id": "a1",
            "status": "pending",
            "action": {"tool_name": "move_room", "arguments": {"room": "회의실 1"}},
            "preview": {
                "title": "회의실 변경",
                "approve_label": "변경 승인",
                "reject_label": "거절",
                "inputs": [{"label": "장소", "key": "room", "max_length": 40}] if edit else [],
            },
        },
    )
    apply_frame(page, sub, view, events=[] if details else None)
    card = page.locator(".approval-preview")
    data = {"approval_id": "a1", "intent": intent}
    if edit:
        card.get_by_label("장소").fill("회의실 2")
        data["edits"] = {"room": "회의실 2"}
        expect(card).to_contain_text("수정 내용 승인")
    card.get_by_role("button", name="변경 승인" if approved else "거절").click()
    decision = sent_command(page, sub, "decision", data)
    view["status"] = "running"
    view["approval"]["status"] = "approved" if approved else "rejected"
    view["approval"]["action"]["arguments"].update(data.get("edits", {}))
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", decision)
    if details:
        apply_frame(page, sub, view, 1, "agent", events=[])
    expect(card).to_contain_text("승인함" if approved else "거절함")
    if edit:
        expect(card).to_contain_text("회의실 2")
    page.locator("#send").click()
    cancel = sent_command(page, sub, "cancel", {})
    assert decision != cancel
    view.update(status="cancelled", message="중지 확인")
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", cancel)
    if details:
        apply_frame(page, sub, view, 2, "result", events=[])
        assert requests == [("POST", "/runs")]
    else:
        expect(page.locator("#transportNotice")).to_contain_text("불러오고 있습니다")
        apply_frame(page, sub, view, 1, "result", revision=1)
    expect(page.locator(".answer")).to_have_text("중지 확인")
    assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 2
    assert [p for method, p in requests if method == "POST"] == ["/runs"]


@pytest.mark.parametrize(
    ("cause", "details"),
    [
        ("no_negotiation", False),
        ("wrong_target", False),
        ("timeout", False),
        ("partial", True),
        ("wrong_target", True),
        ("timeout", True),
        ("lost_result", True),
    ],
)
def test_websocket_command_fallback_never_posts_the_command(websocket, cause, details):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page, commands=True, details=details)
    if cause == "no_negotiation":
        page.wait_for_function("() => !!window.socket")
        page.evaluate("socket.receive({type:'hello',features:['playground.timeline']})")
        assert page.evaluate("socket.sent") == []
    elif cause == "partial":
        socket_greeting(page)
        page.evaluate("""socket.receive({
            type:'features.accepted', features:['playground.commands'], features_id:'f1',
        })""")
        assert [f["type"] for f in page.evaluate("socket.sent")] == ["client.features"]
    else:
        sub = socket_hello(page, commands=True, details=details)
        apply_frame(page, sub, view, events=[] if details else None)
        page.locator("#send").click()
        ids = sent_command(page, sub, "cancel", {})
        if cause == "wrong_target":
            page.evaluate(
                "ids => socket.receive({...ids,sub_id:'other',type:'ack',status:'accepted'})", ids
            )
        elif cause == "lost_result":
            page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", ids)
            page.clock.fast_forward(4000)
        else:
            page.clock.fast_forward(11000)
            page.clock.fast_forward(11000)
        assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 1
    expect(page.locator("#sseTransport")).to_be_checked()
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    emit(page, "result", {**view, "status": "completed", "message": "확인한 결과"})
    expect(page.locator(".answer")).to_have_text("확인한 결과")
    assert [p for method, p in requests if method == "POST"] == ["/runs"]


@pytest.mark.parametrize(
    "fault",
    [
        "sync_status",
        "no_timeline",
        "other_view",
        "other_trace",
        "repeat_trace",
        "gap",
        "revision",
        "result_status",
        "bad_sources",
        "bad_usage",
    ],
)
def test_websocket_details_reject_invalid_frame_before_display_and_resume_sse(websocket, fault):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    start_socket(page, details=True)
    sub = socket_hello(page, details=True)
    final = {**view, "status": "completed", "message": "표시하면 안 되는 결과"}
    if fault == "sync_status":
        frame = socket_frame(sub, final, events=[])
        frame["view"]["status"] = "running"
    else:
        apply_frame(
            page, sub, view, events=[{"run_id": "r1", "sequence": 3, "event_type": "task_started"}]
        )
        event = {"run_id": "r1", "sequence": 4, "event_type": "task_completed"}
        frame = socket_frame(sub, final, 1, "result", events=[event])
        if fault == "no_timeline":
            del frame["timeline"]
        elif fault == "other_view":
            final["run_id"] = "other"
        elif fault == "other_trace":
            event["run_id"] = "other"
        elif fault == "repeat_trace":
            event["sequence"] = 3
        elif fault == "gap":
            frame["seq"] = 2
        elif fault == "revision":
            frame["revision"] = 2
        elif fault == "result_status":
            frame["data"]["status"] = "cancelled"
        elif fault == "bad_sources":
            final["sources"] = {}
        elif fault == "bad_usage":
            final["summary"] = {"bedrock": {}}
    sent = page.evaluate("socket.sent")
    page.evaluate("frame => socket.receive(frame)", frame)
    expect(page.locator("#sseTransport")).to_be_checked()
    expect(page.locator("#transportNotice")).to_contain_text("SSE")
    assert page.evaluate("socket.closed && socket.sent") == sent
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    expect(page.locator("#steps li")).to_have_count(0)
    expect(page.locator(".answer")).not_to_contain_text(final["message"])
    emit(page, "result", {**view, "status": "completed", "message": "이어진 답변"})
    expect(page.locator(".answer")).to_have_text(["이어진 답변"])
    assert requests == [("POST", "/runs")]


@pytest.mark.parametrize("completion", ["sse", "lookup"])
def test_websocket_details_stalled_after_answer_resumes_without_resubmitting(websocket, completion):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page, details=True)
    sub = socket_hello(page, details=True)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, sub, view, events=[])
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("월요일")
    card.get_by_role("button", name="답변").click()
    answer = sent_command(page, sub, "answer", {"question_id": "q1", "text": "월요일"})
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", answer)
    page.clock.fast_forward(5000)
    assert requests == [("POST", "/runs")]
    assert page.evaluate("subscriptions") == []
    # 복구 시 상태 조회와 SSE가 동시에 시작된다. 먼저 끝낼 경로에만 최종 답변을 준다.
    result = {**view, "status": "completed", "clarification": None, "message": "이어진 결과"}
    if completion == "lookup":
        view.update(result)
    else:
        view.update(status="running", clarification=None)
    page.clock.fast_forward(6000)
    expect(page.locator("#sseTransport")).to_be_checked()
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    if completion == "sse":
        emit(page, "result", result)
    expect(page.locator(".answer")).to_have_text("이어진 결과")
    assert page.evaluate("window.stream === null")
    assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 1
    assert [path for method, path in requests if method == "POST"] == ["/runs"]


@pytest.mark.parametrize("kind", ["approval", "clarification"])
def test_websocket_details_invalid_card_recovers_same_target_over_sse(websocket, kind):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    start_socket(page, details=True)
    sub = socket_hello(page, details=True)
    if kind == "approval":
        card = {"approval_id": "a1", "status": "pending"}
        missing = {"action": {"tool_name": "move_room", "arguments": {"room": "회의실 1"}}}
    else:
        card = {"question_id": "q1", "preview": {"kind": "single_choice", "title": "요일"}}
        missing = {
            "preview": {
                **card["preview"],
                "submit_label": "답변",
                "options": [{"id": "mon", "label": "월요일"}, {"id": "tue", "label": "화요일"}],
            }
        }
    card["expires_at"] = "2030-04-08T12:00:00Z"
    view.update({"status": "waiting_" + kind, kind: card})
    frame = socket_frame(sub, view, events=[])
    page.evaluate("frame => socket.receive(frame)", frame)
    expect(page.locator("#sseTransport")).to_be_checked()
    selector = page.locator(f".{kind}-preview")
    expect(selector).to_have_count(0)
    assert page.evaluate("socket.sent.every(f => f.type !== 'applied')")
    card.update(missing)
    emit(page, kind, {"run_id": "r1"})
    expect(selector).to_have_count(1)
    if kind == "approval":
        expect(selector.get_by_role("button", name="거절")).to_be_enabled()
    else:
        expect(selector.get_by_role("radio", name="월요일")).to_be_enabled()
    assert requests == [("POST", "/runs"), ("GET", "/runs/r1")]


@pytest.mark.parametrize("cause", ["unknown", "no_response", "stalled_lookup"])
def test_websocket_unconfirmed_stop_offers_manual_http_stop_only(websocket, cause):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page, commands=True)
    sub = socket_hello(page, commands=True)
    apply_frame(page, sub, view)
    held = []
    page.route("**/runs/r1", held.append)
    page.locator("#send").click()
    ids = sent_command(page, sub, "cancel", {})
    if cause == "stalled_lookup":
        with page.expect_request("**/runs/r1"):
            page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", ids)
        page.clock.fast_forward(4000)
    elif cause == "no_response":
        page.clock.fast_forward(11000)
        page.clock.fast_forward(11000)
    else:
        page.evaluate(
            "ids => socket.receive({...ids,type:'error',code:'unknown_outcome',retryable:false})",
            ids,
        )
    expect(page.locator("#transportNotice")).to_contain_text("다시 중지")
    page.evaluate("() => { EventSource.OPEN = 1; stream.readyState = 1; stream.onopen(); }")
    expect(page.locator("#hint")).to_contain_text("실행 중지 여부를 확인하지 못했습니다")
    expect(page.locator("#send")).to_be_enabled()
    assert len(held) == int(cause == "stalled_lookup")
    expect(page.locator("#sseTransport")).to_be_checked()
    assert [p for method, p in requests if method == "POST"] == ["/runs"]
    view.update(status="cancelled", message="중지 확인")
    page.route("**/runs/r1/cancel", lambda route: route.fulfill(json=view))
    with page.expect_request("**/runs/r1/cancel"):
        page.locator("#send").click()
    assert [p for method, p in requests if method == "POST"] == ["/runs", "/runs/r1/cancel"]
    assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 1
    emit(page, "result", view)
    expect(page.locator(".answer")).to_have_text("중지 확인")
    expect(page.locator("#hint")).not_to_contain_text("실행 중지 여부")
    expect(page.locator("#transportNotice")).to_be_empty()


def test_websocket_manual_retry_keeps_finished_post_without_reconnecting(websocket):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    bodies = []

    def accept(route):
        bodies.append(route.request.post_data_json)
        if len(bodies) == 1:
            route.abort()
        else:
            route.fulfill(json={**view, "status": "completed", "message": "기존 실행 완료"})

    page.route("**/runs", accept)
    start_socket(page)
    expect(page.locator(".answer")).to_contain_text("접수 여부를 확인하지 못했습니다")
    start_socket(page)
    expect(page.locator(".answer.completed")).to_have_text("기존 실행 완료")
    assert requests == [("POST", "/runs")] * 2
    assert bodies[0] == bodies[1] and bodies[0]["request_id"]
    assert page.evaluate("!window.socket && !subscriptions.length && !sessionStorage.length")


@pytest.mark.parametrize("details", [False, True])
def test_websocket_initial_snapshot_can_already_be_final(websocket, details):
    from playwright.sync_api import expect

    page, view, _, events, requests = websocket
    start_socket(page, details=details)
    sub = socket_hello(page, details=details)
    view.update(status="completed", message="즉시 완료")
    events.append({"run_id": "r1", "sequence": 1, "event_type": "task_completed"})
    apply_frame(page, sub, view, events=events if details else None)
    expect(page.locator(".answer")).to_have_text("즉시 완료")
    expect(page.locator("#steps li.completed")).to_have_count(1)
    expected = [("POST", "/runs")]
    if not details:
        expected.append(("GET", "/runs/r1/timeline?after=0"))
    assert requests == expected
    assert page.evaluate("socket.closed && !subscriptions.length")


def test_websocket_approval_and_cancel_use_http_once_and_wait_for_trace(websocket):
    from playwright.sync_api import expect

    page, view, decisions, events, requests = websocket
    start_socket(page)
    sub = socket_hello(page)
    apply_frame(page, sub, view)
    view.update(
        status="waiting_approval",
        approval={
            "approval_id": "a1",
            "expires_at": "2030-04-08T12:00:00Z",
            "status": "pending",
            "action": {"tool_name": "move_room", "arguments": {}},
            "preview": {
                "title": "회의실 변경",
                "approve_label": "변경 승인",
                "reject_label": "거절",
            },
        },
    )
    apply_frame(page, sub, view, 1, "approval")
    card = page.locator(".approval-preview")
    card.get_by_role("button", name="변경 승인").click()
    expect(card).to_contain_text("승인함")
    assert decisions == [{"approval_id": "a1", "approve": True}]
    view.update(status="cancelled", message="실행 중지", progress_preview=None)
    page.route("**/runs/r1/cancel", lambda route: route.fulfill(json=view))
    with page.expect_response("**/runs/r1/cancel"):
        page.get_by_role("button", name="실행 중지").click()
    assert not page.evaluate("socket.closed")
    events.append({"sequence": 1, "event_type": "task_cancelled"})
    apply_frame(page, sub, view, 2, "result")
    expect(page.locator("#steps li.cancelled")).to_have_count(1)
    expect(page.locator(".answer")).to_have_text("실행 중지")
    assert page.evaluate("socket.closed && !subscriptions.length")
    assert [path for method, path in requests if method == "POST"] == [
        "/runs",
        "/runs/r1/decision",
        "/runs/r1/cancel",
    ]


@pytest.mark.parametrize("disconnect", [False, True])
def test_websocket_confirmed_cancel_does_not_wait_forever(websocket, disconnect):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page)
    sub = socket_hello(page)
    apply_frame(page, sub, view)
    view.update(status="cancelled", message="중지 확인")
    page.route("**/runs/r1/cancel", lambda route: route.fulfill(json=view))
    with page.expect_response("**/runs/r1/cancel"):
        page.get_by_role("button", name="실행 중지").click()
    expect(page.locator("#transportNotice")).to_contain_text("불러오고 있습니다")
    if disconnect:
        page.evaluate("socket.onclose()")
    else:
        page.clock.fast_forward(4000)
    expect(page.locator(".answer.cancelled")).to_have_text("중지 확인")
    expect(page.locator("#wsTransport")).to_be_enabled()
    assert page.evaluate("socket.closed && !subscriptions.length")
    assert [path for method, path in requests if method == "POST"] == ["/runs", "/runs/r1/cancel"]


def test_websocket_confirmed_cancel_wins_over_late_answer_lookup_and_stale_card(websocket):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page)
    sub = socket_hello(page)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, sub, view)
    pending = []
    page.route("**/runs/r1/answer", lambda route: route.abort())
    page.route("**/runs/r1", pending.append)
    cancelled = {"run_id": "r1", "status": "cancelled", "message": "중지 확인"}
    page.route("**/runs/r1/cancel", lambda route: route.fulfill(json=cancelled))
    card = page.locator(".clarification-preview")
    card.get_by_label("추가 질문 답변").fill("화요일")
    with page.expect_request("**/runs/r1"):
        card.get_by_role("button", name="답변").click()
    page.get_by_role("button", name="실행 중지").click()
    expect(page.locator("#transportNotice")).to_contain_text("불러오고 있습니다")
    expect(card).to_have_count(0)
    with page.expect_response("**/runs/r1") as response:
        pending[0].fulfill(status=404, json={"detail": "조회 불가"})
    response.value.finished()
    view["clarification"]["question_id"] = "q2"
    apply_frame(page, sub, view, 1, "clarification")
    expect(card).to_have_count(0)
    page.clock.fast_forward(4000)
    expect(page.locator(".answer.cancelled")).to_have_text("중지 확인")
    assert [path for method, path in requests if method == "POST"] == [
        "/runs",
        "/runs/r1/answer",
        "/runs/r1/cancel",
    ]


def test_websocket_coalesces_updates_and_acknowledges_after_display(websocket):
    page, view, _, events, requests = websocket
    start_socket(page)
    sub = socket_hello(page)
    apply_frame(page, sub, view)
    events.append({"event_type": "task_started", "sequence": 1})
    # 한 번의 화면 갱신 도중 미확인 한도만큼 알림을 받아도 조회를 동시에 시작하지 않는다.
    before = page.evaluate(
        """sub => {
            for (let seq = 1; seq <= 64; seq++) {
                socket.receive({...sub, type:'event', seq, revision:seq+1, kind:'agent', data:{status:'running'}});
            }
            return socket.sent.at(-1).seq;
        }""",
        sub,
    )
    assert before == 0
    page.wait_for_function("() => socket.sent.at(-1).seq === 64")
    assert page.evaluate("socket.sent.slice(1).map(frame => frame.seq)") == [0, 1, 64]
    assert page.locator("#steps li").count() == 1
    assert requests == [
        ("POST", "/runs"),
        ("GET", "/runs/r1/timeline?after=0"),
        ("GET", "/runs/r1/timeline?after=0"),
        ("GET", "/runs/r1/timeline?after=1"),
    ]


@pytest.mark.parametrize("commands", [False, True])
def test_websocket_reconnects_once_and_unlocks_the_same_draft_after_sync(websocket, commands):
    from playwright.sync_api import expect

    page, view, answers, events, requests = websocket
    start_socket(page, commands=commands)
    first = socket_hello(page, commands=commands)
    expires = "2030-04-08T12:00:00Z"
    if commands:
        view.update(
            status="waiting_approval",
            approval={
                "approval_id": "a1",
                "expires_at": expires,
                "status": "pending",
                "action": {
                    "tool_name": "move_room",
                    "arguments": {"room": "회의실 1", "day": "월요일"},
                },
                "preview": {
                    "title": "회의실 변경",
                    "approve_label": "변경 승인",
                    "reject_label": "거절",
                    "inputs": [{"label": "장소", "key": "room", "max_length": 40}],
                },
            },
        )
        card, draft = page.locator(".approval-preview"), "회의실 2"
    else:
        view.update(
            status="waiting_clarification",
            clarification={
                "question_id": "q1",
                "expires_at": expires,
                "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
            },
        )
        card, draft = page.locator(".clarification-preview"), "월요일"
    events.append({"event_type": "model_started", "call_index": 1, "sequence": 3})
    apply_frame(page, first, view)
    card.locator("textarea").fill(draft)
    expect(page.locator("#steps li.running")).to_have_count(1)
    page.clock.install(time="2026-01-01T00:00:00Z")
    page.clock.pause_at("2026-01-01T00:00:05Z")
    # 같은 단절에 오류와 종료가 모두 와도 재구독 예약은 하나다.
    page.evaluate(
        "socket.onclose(); socket.onerror()" if commands else "socket.onerror(); socket.onclose()"
    )
    expect(card).to_have_js_property("inert", True)
    expect(page.locator("#transportNotice")).not_to_be_empty()
    page.clock.fast_forward(249)
    assert page.evaluate("sockets.length === 1 && socket.closed && !subscriptions.length")
    page.clock.fast_forward(251)
    page.clock.resume()
    assert page.evaluate("sockets.length") == 2
    second = socket_hello(page, commands=commands)
    assert second["sub_id"] != first["sub_id"]
    if commands:
        expect(page.locator("#send")).to_be_disabled()
    expect(card).to_have_js_property("inert", True)
    # 이전 연결의 늦은 알림은 새 구독과 무관하다. 서버가 더 이른 지점으로 복구됐을 수 있다.
    page.evaluate("sockets[0].receive({type:'hello'}); sockets[0].onclose()")
    events[:] = [{"event_type": "task_started", "sequence": 1}]
    if commands:
        view["approval"]["action"]["arguments"] = {"day": "월요일", "room": "회의실 1"}
    apply_frame(page, second, view)
    expect(page.locator("#transportNotice")).to_be_empty()
    expect(page.locator("#steps li.running")).to_have_count(0)
    expect(page.locator("#steps li.started")).to_have_count(1)
    expect(page.locator("#send")).to_be_enabled()
    expect(card).to_have_count(1)
    expect(card).to_have_js_property("inert", False)
    expect(card.locator("textarea")).to_have_value(draft)
    assert requests == [
        ("POST", "/runs"),
        ("GET", "/runs/r1/timeline?after=0"),
        ("GET", "/runs/r1/timeline?after=0"),
    ]
    assert page.evaluate(
        "!subscriptions.length && sockets.every(s => s.sent.every(f => f.type !== 'command'))"
    )
    if commands:
        card.get_by_role("button", name="변경 승인").click()
        sent_command(
            page,
            second,
            "decision",
            {
                "approval_id": "a1",
                "intent": "approve_with_edits",
                "edits": {"room": draft},
            },
        )
        assert page.evaluate("socket.sent.filter(f => f.type === 'command').length") == 1
    else:
        card.get_by_role("button", name="답변").click()
        expect(card).to_have_count(0)
        assert answers == [{"question_id": "q1", "text": draft}]


@pytest.mark.parametrize(
    "change", ["question", "expiry", "completed", "pagehide", "denied", "sse_running"]
)
def test_websocket_reconnect_uses_only_the_current_admin_view(websocket, change):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.goto(page.url + "admin/")
    page.locator("#connection.ready").wait_for()
    page.clock.install()
    start_socket(page, commands=True)
    first = socket_hello(page, "/admin", commands=True)
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    apply_frame(page, first, view)
    card = page.locator(".clarification-preview")
    card.locator("textarea").fill("이전 초안")
    if change == "denied":
        page.evaluate("socket.onclose({code:1008})")
    elif change == "pagehide":
        page.evaluate("socket.onclose(); window.dispatchEvent(new Event('pagehide'))")
    else:
        page.evaluate("socket.onclose({code:1006})")
    page.clock.fast_forward(1000)
    assert [path for method, path in requests if method == "POST"] == ["/admin/runs"]
    if change in {"pagehide", "denied"}:
        assert page.evaluate("sockets.length") == 1
        assert page.evaluate("subscriptions") == (
            [] if change == "pagehide" else ["/admin/runs/r1/events"]
        )
        return
    if change == "sse_running":
        page.evaluate("socket.onclose()")
        assert page.evaluate("subscriptions") == ["/admin/runs/r1/events"]
        # 이전 대기 알림을 SSE로 다시 받았지만 다른 탭에서 이미 답했다.
        view.update(status="running", clarification=None)
        emit(page, "clarification", {"run_id": "r1"})
        expect(card).to_have_count(0)
        expect(page.locator("#status")).to_have_text("실행 중")
        assert requests[-1] == ("GET", "/admin/runs/r1")
        assert [path for method, path in requests if method == "POST"] == ["/admin/runs"]
        return
    second = socket_hello(page, "/admin", commands=True)
    if change == "question":
        view["clarification"].update(question_id="q2")
    elif change == "expiry":
        view["clarification"].update(expires_at="2030-04-08T12:05:00Z")
    else:
        view.update(status="completed", message="완료된 결과", clarification=None)
    apply_frame(page, second, view)
    if change in {"question", "expiry"}:
        expect(card).to_have_count(1)
        expect(card.locator("textarea")).to_have_value("")
        question_id = "q2" if change == "question" else "q1"
        expect(card.locator(".preview-notice")).to_have_id("answer-notice-" + question_id)
    else:
        expect(card).to_have_count(0)
        expect(page.locator(".answer.completed")).to_have_text("완료된 결과")
        assert page.evaluate("socket.closed && !sessionStorage.length && !localStorage.length")
    assert page.evaluate("sockets.every(s => !s.sent.some(f => f.type === 'command'))")
    assert page.evaluate("subscriptions") == []
    assert requests == [
        ("POST", "/admin/runs"),
        ("GET", "/admin/runs/r1/timeline?after=0"),
        ("GET", "/admin/runs/r1/timeline?after=0"),
    ]


def test_websocket_reconnect_ignores_late_timeline_and_stops_after_second_disconnect(websocket):
    from playwright.sync_api import expect

    page, view, _, events, requests = websocket
    page.clock.install()
    start_socket(page)
    first = socket_hello(page)
    events.append({"event_type": "task_started", "sequence": 1})
    apply_frame(page, first, view)
    # 취소 신호가 도착해도 이전 조회 결과를 돌려주는 경우를 모의한다.
    page.evaluate(
        """sub => {
        const fetch = window.fetch;
        window.fetch = (url, options) => {
            window.fetch = fetch;
            window.oldSignal = options.signal;
            return new Promise(resolve => {
                window.finishOld = () => resolve(Response.json({
                    view: {run_id:'r1',status:'completed',message:'이전 조회'}, events:[],
                }));
            });
        };
        socket.receive({...sub, type:'event', seq:1, revision:2, kind:'agent', data:{status:'running'}});
        socket.onclose();
    }""",
        first,
    )
    assert page.evaluate("oldSignal.aborted")
    page.clock.fast_forward(1000)
    second = socket_hello(page)
    apply_frame(page, second, view)
    page.evaluate("finishOld()")
    page.clock.fast_forward(11000)
    expect(page.locator("#status")).to_have_text("실행 중")
    assert page.evaluate("!socket.closed && !subscriptions.length")
    page.evaluate("socket.onclose()")
    page.clock.fast_forward(1000)
    assert page.evaluate("sockets.length") == 2
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    assert [path for method, path in requests if method == "POST"] == ["/runs"]


def test_websocket_disconnect_while_cancel_is_unconfirmed_never_repeats_command(websocket):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    page.clock.install()
    start_socket(page, commands=True)
    sub = socket_hello(page, commands=True)
    apply_frame(page, sub, view)
    page.locator("#send").click()
    ids = sent_command(page, sub, "cancel", {})
    page.evaluate("socket.onerror(); socket.onclose()")
    expect(page.locator("#sseTransport")).to_be_checked()
    page.evaluate("ids => socket.receive({...ids,type:'ack',status:'accepted'})", ids)
    page.clock.fast_forward(11000)
    assert page.evaluate("sockets.length === 1 && socket.closed")
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    assert page.evaluate("socket.sent.filter(f => f.type.startsWith('command')).length") == 1
    assert [path for method, path in requests if method == "POST"] == ["/runs"]
    emit(page, "result", {**view, "status": "cancelled", "message": "중지 확인"})
    expect(page.locator(".answer.cancelled")).to_have_text("중지 확인")


@pytest.mark.parametrize("failure", ["unsupported", "no_sync", "error", "gap", "disconnect"])
def test_websocket_falls_back_to_same_sse_run_once(websocket, failure):
    from playwright.sync_api import expect

    page, view, _, events, requests = websocket
    page.clock.install()
    if failure == "unsupported":
        page.evaluate("window.WebSocket = undefined")
    start_socket(page)
    if failure != "unsupported":
        sub = socket_hello(page)
        if failure == "no_sync":
            page.clock.fast_forward(12000)
        elif failure == "error":
            page.evaluate("socket.receive({type:'error', code:'unsupported', retryable:false})")
        else:
            events.extend(
                [
                    {"sequence": 1, "event_type": "task_started"},
                    {"sequence": 2, "event_type": "model_started", "call_index": 1},
                ]
            )
            apply_frame(page, sub, view)
            expect(page.locator("#steps li.running")).to_have_count(1)
            page.clock.fast_forward(60000)
            assert page.evaluate("!socket.closed && !subscriptions.length")
            if failure == "gap":
                page.evaluate(
                    "sub => socket.receive({...sub,type:'event',seq:2,revision:2,kind:'agent',data:{status:'running'}})",
                    sub,
                )
            else:
                page.evaluate("socket.onerror(); socket.onclose()")
                page.clock.fast_forward(1000)
                assert page.evaluate("sockets.length === 2 && !subscriptions.length")
                page.evaluate("socket.onclose()")
        # 이미 닫힌 연결의 뒤늦은 알림과 close로 구독을 추가하면 안 된다.
        assert page.evaluate("socket.closed")
        page.evaluate("socket.onclose(); socket.receive({type:'hello'})")
        page.clock.fast_forward(1000)
        assert page.evaluate("sockets.length") == (2 if failure == "disconnect" else 1)
    expect(page.locator("#transportNotice")).to_contain_text("SSE")
    expect(page.locator("#sseTransport")).to_be_checked()
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    assert page.evaluate("({...sessionStorage})") == {"hearts-run": "r1"}
    emit(page, "message", {"sequence": 1, "event_type": "task_started"})
    emit(page, "message", {"sequence": 2, "event_type": "model_completed", "call_index": 1})
    expect(page.locator("#steps li.running")).to_have_count(0)
    expect(page.locator("#steps li.completed")).to_have_count(1)
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "이어진 답변"})
    expect(page.locator(".answer")).to_have_text(["이어진 답변"])
    page.locator("#openTrace").click()
    page.locator("#json").click()
    assert page.locator("#detail pre").inner_text().count("task_started") == 1
    assert [path for method, path in requests if method == "POST"] == ["/runs"]


@pytest.mark.parametrize("failed", ["disconnect", "503"])
def test_retry_start_reuses_request_id_only_after_unconfirmed_response(playground, failed):
    from playwright.sync_api import expect

    page, _, _ = playground
    posts = []

    def accept(route):
        posts.append(route.request.post_data_json)
        if len(posts) == 1:
            if failed == "disconnect":
                route.abort()
            else:
                route.fulfill(status=503, json={"detail": "저장 미확인"})
            return
        route.fulfill(status=202, json={"run_id": f"r{len(posts)}", "status": "running"})

    page.route("**/runs", accept)
    message = "다시 보낼 요청"
    page.locator("#question").fill(message)
    page.locator("#send").click()
    expect(page.locator(".answer")).to_contain_text("접수 여부")
    assert len(posts) == 1 and UUID(posts[0]["request_id"]).version == 4
    assert page.evaluate("({...sessionStorage, ...localStorage})") == {}
    start(page, message)
    assert posts[0] == posts[1]
    emit(page, "result", {"run_id": "r2", "status": "completed", "message": "처리 완료"})
    start(page, message)
    assert posts[2]["request_id"] != posts[1]["request_id"]
    # 마지막으로 완료된 답에 이어 말한다. 새 대화를 누르면 잇지 않는다.
    assert "previous_run_id" not in posts[1] and posts[2]["previous_run_id"] == "r2"
    emit(page, "result", {"run_id": "r3", "status": "failed", "message": "실패"})
    start(page, message)
    assert posts[3]["previous_run_id"] == "r2"
    emit(page, "result", {"run_id": "r4", "status": "completed", "message": "처리 완료"})
    page.locator("#reset").click()
    start(page, message)
    assert "previous_run_id" not in posts[4]


@pytest.mark.parametrize("base", ["", "/admin"])
def test_reload_resumes_running_run_without_resubmitting(playground, base):
    from playwright.sync_api import expect

    page, view, _ = playground
    if base:
        page.goto(page.url + "admin/")
        page.locator("#connection.ready").wait_for()
    requests = []

    def track(request):
        path = urlsplit(request.url).path
        if "/runs" in path:
            requests.append((request.method, path))

    page.on("request", track)
    page.locator("#mode").select_option("openai")
    view["mode"] = "openai"
    start(page, "저장하지 않을 요청")
    assert page.evaluate("({...sessionStorage})") == {"hearts-run" + base: "r1"}
    assert page.evaluate("({...localStorage})") == {}

    view["progress_preview"] = {"stage": "tool", "title": "도구 실행 중"}
    # 다른 탭의 대기 기록보다 현재 탭의 실행이 우선한다.
    page.evaluate("key => localStorage.setItem(key, 'r2')", "hearts-run" + base)
    reload_playground(page)
    assert requests == [("POST", base + "/runs"), ("GET", base + "/runs/r1")]
    assert page.evaluate("subscriptions") == [base + "/runs/r1/events"]
    expect(page.locator("#mode")).to_have_value("openai")
    expect(page.locator(".progress-preview")).to_contain_text("도구 실행 중")
    expect(page.get_by_role("button", name="실행 중지")).to_be_enabled()
    # 다른 탭에서 응답을 기다리는 실행은 이 탭의 완료나 새 대화가 지우면 안 된다.
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "조회 완료"})
    expect(page.locator(".answer")).to_have_text(["조회 완료"])
    assert page.evaluate("({...sessionStorage})") == {}
    page.locator("#reset").click()
    assert page.evaluate("({...localStorage})") == {"hearts-run" + base: "r2"}


def test_reset_idle_tab_preserves_another_tabs_waiting_run(playground):
    page, _, _ = playground
    page.evaluate("localStorage.setItem('hearts-run', 'r2')")
    page.locator("#reset").click()
    assert page.evaluate("localStorage.getItem('hearts-run')") == "r2"


def test_reload_can_cancel_the_original_run(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    view["mode"] = "mock"
    start(page, "실행 도중 새로고침")
    reload_playground(page)
    result = {"run_id": "r1", "status": "cancelled", "message": "실행 중지"}
    page.route("**/runs/r1/cancel", lambda route: route.fulfill(json=result))
    with page.expect_request("**/runs/r1/cancel") as cancel:
        page.get_by_role("button", name="실행 중지").click()
    assert cancel.value.method == "POST"
    emit(page, "result", result)
    expect(page.locator(".answer")).to_have_text("실행 중지")
    assert page.evaluate("sessionStorage.getItem('hearts-run')") is None


def test_uncertain_cancellation_keeps_run_until_confirmed(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    view["mode"] = "mock"
    start(page, "중지 요청")
    page.route(
        "**/runs/r1/cancel",
        lambda route: route.fulfill(status=503, json={"detail": "저장 미확인"}),
        times=1,
    )
    stop = page.get_by_role("button", name="실행 중지")
    stop.click()
    expect(page.locator("#hint.error")).to_contain_text("중지 여부를 확인하지 못했습니다")
    expect(stop).to_be_enabled()
    expect(page.locator("#status")).to_have_text("실행 중")
    assert page.evaluate("sessionStorage.getItem('hearts-run')") == "r1"
    reload_playground(page)
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    emit(page, "result", {"run_id": "r1", "status": "cancelled", "message": "실행 중지"})
    expect(page.locator("#status")).to_have_text("중지됨")
    assert page.evaluate("sessionStorage.getItem('hearts-run')") is None


def test_reload_shows_finished_run_once_without_subscribing(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    start(page, "완료 직전 새로고침")
    view.update(mode="mock", status="completed", message="처리 완료")
    reload_playground(page)
    expect(page.locator(".answer")).to_have_text(["처리 완료"])
    expect(page.locator("#question")).to_be_enabled()
    assert page.evaluate("subscriptions") == []
    assert page.evaluate("sessionStorage.getItem('hearts-run')") is None
    reload_playground(page)
    expect(page.locator(".answer")).to_have_count(0)


@pytest.mark.parametrize(
    ("status", "reset"), [(403, False), (404, False), (422, False), (503, False), (503, True)]
)
def test_reload_retries_only_temporary_failures_unless_reset(playground, status, reset):
    from playwright.sync_api import expect

    page, view, _ = playground
    view["mode"] = "mock"
    start(page, "실행 조회")
    page.route(
        "**/runs/r1",
        lambda route: route.fulfill(status=status, json={"detail": "조회 실패"}),
        times=1,
    )
    reload_playground(page)
    expect(page.locator("#hint.error")).to_be_visible()
    expect(page.locator("#question")).to_be_enabled()
    assert page.evaluate("subscriptions") == []
    expected = "r1" if status == 503 else None
    assert page.evaluate("sessionStorage.getItem('hearts-run')") == expected
    if reset:
        page.locator("#reset").click()
        assert page.evaluate("sessionStorage.getItem('hearts-run')") is None
    reload_playground(page)
    assert page.evaluate("subscriptions") == (
        ["/runs/r1/events"] if status == 503 and not reset else []
    )


def test_blocked_storage_still_allows_live_results(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.route(
        "**/config",
        lambda route: route.fulfill(json={"default_mode": "mock", "phone_enabled": True}),
    )
    page.add_init_script("""
        for (const key of ["sessionStorage", "localStorage"]) {
          Object.defineProperty(window, key, {get() { throw new DOMException("blocked", "SecurityError"); }});
        }
    """)
    reload_playground(page)
    start(page, "저장소 차단")
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "조회 완료"})
    expect(page.locator(".answer")).to_have_text("조회 완료")


def test_logout_forgets_running_run_before_redirect(playground):
    page, _, _ = playground
    config = {"default_mode": "mock", "shared": True, "web_session": True}
    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/logout", lambda route: route.fulfill(status=204))
    reload_playground(page)
    start(page, "로그아웃 전 요청")
    assert page.evaluate("sessionStorage.getItem('hearts-run')") == "r1"
    with page.expect_event("framenavigated"):
        page.locator("#logout").click()
    page.locator("#connection.ready").wait_for()
    assert page.evaluate("sessionStorage.getItem('hearts-run')") is None
    assert page.evaluate("subscriptions") == []


def test_usage_stays_with_each_answer(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    page.locator("#mode").select_option("openai")
    rows = page.locator(".answer .answer-usage")
    for index, (model, tokens, ms, cost) in enumerate(
        [("gpt-6-luna", 120, 850, 0.000052), ("gpt-6.1-terra", 1708, 3650, 0.0011502)], start=1
    ):
        view["run_id"] = f"r{index}"
        start(page, f"질문 {index}")
        expect(rows).to_have_count(index - 1)
        usage = {
            "total_requests": 1,
            "agent_calls": 1,
            "browser_calls": 0,
            "retries": 0,
            "input_tokens": tokens,
            "output_tokens": 78,
            "estimated_cost_usd": cost,
            "standard_cost_usd": 0.000051 if index == 1 else 0.002098,
            "cache_read_tokens": 0 if index == 1 else 1024,
            "cache_write_tokens": 40 if index == 1 else 100,
            "cache_savings_usd": -0.000001 if index == 1 else 0.0009478,
            "models": [{"model_id": model, "requests": 1, "estimated_cost_usd": cost}],
        }
        emit(
            page,
            "result",
            {
                "run_id": view["run_id"],
                "status": "completed",
                "message": f"답변 {index}",
                "summary": {"bedrock": usage, "duration_ms": ms, "tool_calls": 0},
            },
        )
    expect(rows).to_have_count(2)
    expect(rows.first.locator("span")).to_have_text(
        [
            "gpt-6-luna",
            "198 토큰",
            "850 ms",
            "캐시 적용 예상 비용 $0.000052",
            "캐시 추가 비용 $0.000001",
        ]
    )
    expect(rows.last.locator("span")).to_have_text(
        [
            "gpt-6.1-terra",
            "1,786 토큰",
            "3.65 s",
            "캐시 적용 예상 비용 $0.0011502",
            "캐시 절감 $0.0009478",
        ]
    )
    expect(page.locator("#estimatedCost")).to_have_text("$0.0011502")
    expect(page.locator("#cacheDetails")).to_have_text(
        "캐시 읽기 1,024 · 쓰기 100 토큰 · 캐시 미적용 시 $0.002098 · 캐시 절감 $0.0009478"
    )
    assert rows.evaluate_all("rows => rows.every(el => el.scrollWidth <= el.clientWidth)")
    expect(page.locator("#modelBreakdown strong")).to_have_text("gpt-6.1-terra")
    page.locator("#reset").click()
    expect(rows).to_have_count(0)


def test_cached_answer_shows_standard_price_for_the_whole_run(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.locator("#mode").select_option("openai")
    start(page, "두 일정을 비교해 줘")
    usage = {
        "total_requests": 2,
        "agent_calls": 2,
        "browser_calls": 0,
        "retries": 0,
        "input_tokens": 24,
        "output_tokens": 8,
        "estimated_cost_usd": None,
        "standard_cost_usd": 0.0000352,
        "models": [
            {"model_id": "gpt-6-luna", "requests": 1, "estimated_cost_usd": 0.0000032},
            {"model_id": "gpt-6.1-terra", "requests": 1, "estimated_cost_usd": None},
        ],
    }
    emit(page, "result", {"status": "completed", "message": "답변", "summary": {"bedrock": usage}})
    expect(page.locator(".answer-cost")).to_have_text("예상 비용 미확인")
    expect(page.locator(".answer-cache")).to_have_text("캐시 미적용 시 $0.0000352")
    expect(page.locator("#estimatedCost")).to_have_text("미확인")
    expect(page.locator("#cacheDetails")).to_have_text("캐시 미적용 시 $0.0000352")
    assert page.locator(".answer-usage").evaluate("el => el.scrollWidth <= el.clientWidth")


def test_multiple_models_and_missing_usage(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.locator("#mode").select_option("openai")
    start(page, "여러 도구를 사용하는 요청")
    models = ["gpt-6-luna", "gpt-6.1-terra", "global.amazon.nova-2-lite-v1:0"]
    emit(
        page,
        "result",
        {
            "status": "completed",
            "message": "답변",
            "summary": {
                "duration_ms": 2010,
                "input_tokens": 100,
                "output_tokens": 20,
                "bedrock": {
                    "total_requests": 3,
                    "agent_calls": 2,
                    "browser_calls": 1,
                    "retries": 0,
                    "models": [{"model_id": model, "requests": 1} for model in models],
                },
            },
        },
    )
    row = page.locator(".answer-usage")
    expect(row.locator(".answer-model")).to_have_text(models)
    expect(row).to_contain_text("토큰 미확인")
    expect(row.locator(".answer-cost")).to_have_text("예상 비용 미확인")
    assert row.evaluate("el => el.scrollWidth <= el.clientWidth")


@pytest.mark.parametrize(
    ("mode", "calls", "label", "tokens", "cost"),
    [
        ("mock", 1, "Mock", "0 토큰", "$0.00"),
        ("openai", 0, "모델 호출 없음", "0 토큰", "$0.00"),
        ("openai", 1, "모델 미확인", "토큰 미확인", "미확인"),
    ],
)
def test_answer_without_model_breakdown(playground, mode, calls, label, tokens, cost):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.locator("#mode").select_option(mode)
    start(page, "질문")
    emit(
        page,
        "result",
        {
            "status": "completed",
            "message": "답변",
            "summary": {"model_calls": calls, "duration_ms": 0},
        },
    )
    expect(page.locator(".answer-usage span")).to_have_text(
        [label, tokens, "0 ms", f"예상 비용 {cost}"]
    )
    expect(page.locator(".budget-alert")).to_have_count(0)


@pytest.mark.parametrize(("scope", "label"), [("key", "이 API 키"), ("user", "내 계정")])
def test_budget_alerts_stay_with_answers_even_when_blocked_before_send(playground, scope, label):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.locator("#mode").select_option("openai")
    start(page, "첫 질문")
    emit(
        page,
        "result",
        {
            "status": "completed",
            "message": "첫 답변",
            "summary": {
                "model_calls": 1,
                "budget_alerts": [{"scope": scope, "status": "warning"}],
            },
        },
    )
    start(page, "두 번째 질문")
    emit(
        page,
        "result",
        {
            "status": "failed",
            "message": "추가 호출을 중단했습니다.",
            "summary": {
                "model_calls": 0,
                "failure_code": "BUDGET_EXCEEDED",
                "budget_alerts": [
                    {"scope": "server", "status": "exhausted"},
                    {"scope": scope, "status": "insufficient"},
                ],
            },
        },
    )
    answers = page.locator(".answer")
    expect(answers.first.locator(".budget-alert")).to_contain_text(f"{label} · 오늘 예산을 80%")
    expect(answers.last.locator(".budget-alert")).to_contain_text(
        ["서버 전체 · 오늘 예산 한도에 도달", f"{label} · 오늘 남은 예산"]
    )
    expect(answers.last.locator(".answer-cost")).to_have_text("예상 비용 $0.00")
    assert answers.evaluate_all("rows => rows.every(el => el.scrollWidth <= el.clientWidth)")


@pytest.mark.parametrize(
    "mode,source,kind,expected",
    [
        ("openai", "user", "single_choice", "선택한 항목의 이름을 OpenAI에"),
        ("bedrock", "user", "text", "입력한 답변을 AWS Bedrock에"),
        ("openai", "proactive", "text", "OpenAI에는 답변을 받았다는 사실만"),
        ("bedrock", "proactive", "single_choice", "AWS Bedrock에는 답변을 받았다는 사실만"),
        ("mock", "user", "single_choice", "외부 AI 서비스로 답변을 보내지 않아요"),
    ],
)
def test_answer_notice_uses_run_mode_and_source_before_submission(
    playground, mode, source, kind, expected
):
    from playwright.sync_api import expect

    page, view, answers = playground
    # 설정의 기본 모드(mock)가 아니라 조회한 실행의 모드를 사용한다.
    start(page, "일정 확인")
    caution = "비밀번호나 인증번호 등 민감한 정보는 입력하지 마세요."
    choice = kind == "single_choice"
    view.update(
        mode=mode,
        status="waiting_clarification",
        task_preview={"title": "일정 확인", "source": source},
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {
                "title": "어느 요일인가요?",
                "kind": kind,
                "options": [{"id": "a", "label": "월요일"}, {"id": "b", "label": "화요일"}]
                if choice
                else [],
                "notice": "추가 안내 <b>확인</b>" if choice else caution,
                "submit_label": "답변",
            },
        },
    )
    emit(page, "clarification", {"run_id": "r1", "question_id": "q1"})
    card = page.locator(".clarification-preview")
    notice = card.locator(".preview-notice")
    for restored in (False, True):
        if restored:
            reload_playground(page)
        expect(notice).to_be_visible()
        expect(notice).to_contain_text(expected)
        expect(card).not_to_contain_text("Invalid Date")
        assert notice.inner_text().count(caution) == 1
        if choice:
            expect(notice).to_contain_text("추가 안내 <b>확인</b>")
            expect(notice.locator("b")).to_have_count(0)
        if source == "proactive":
            expect(notice).not_to_contain_text("선택한 항목의 이름을")
            expect(notice).not_to_contain_text("입력한 답변을")
        if mode == "mock":
            expect(notice).not_to_contain_text("OpenAI")
            expect(notice).not_to_contain_text("Bedrock")
        expect(card.locator("fieldset")).to_have_attribute(
            "aria-describedby", notice.get_attribute("id")
        )
        assert not answers


@pytest.mark.parametrize("choice", [True, False])
def test_answer_card_restores_only_run_and_never_sends_approval(playground, choice):
    from playwright.sync_api import expect

    page, view, answers = playground
    start(page, "일정 알려줘")
    view.update(
        mode="mock",
        status="waiting_clarification",
        progress_preview={"title": "답변 대기", "stage": "waiting_clarification"},
        clarification={
            "question_id": "q1",
            "status": "pending",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {
                "title": "어느 요일인가요?",
                "kind": "single_choice" if choice else "text",
                "options": [
                    {"id": "a", "label": "월요일"},
                    {"id": "b", "label": "화요일", "description": "<b>추천</b>"},
                ]
                if choice
                else [],
                "submit_label": "답변",
                "placeholder": "요일 입력" if not choice else None,
            },
        },
    )
    event = {"run_id": "r1", "question_id": "q1"}
    emit(page, "clarification", event)
    card = page.locator(".clarification-preview")
    expect(card).to_contain_text("어느 요일인가요?")
    page.reload()
    expect(card).to_have_count(1)
    expect(page.locator("#status")).to_have_text("답변 대기")
    submit = card.get_by_role("button", name="답변")
    expect(submit).to_be_disabled()
    if choice:
        expect(card).to_contain_text("<b>추천</b>")
        expect(card.locator("b")).to_have_count(0)
        card.get_by_label("화요일").check()
    else:
        text = card.get_by_placeholder("요일 입력")
        text.fill("   ")
        expect(submit).to_be_disabled()
        text.fill(" 화요일 ")
    with page.expect_response("**/runs/r1"):
        emit(page, "clarification", event)
    expect(card).to_have_count(1)
    expect(submit).to_be_enabled()
    assert page.evaluate("() => document.body.scrollWidth <= innerWidth")
    assert "화요일" not in page.evaluate("() => JSON.stringify(localStorage)")
    if not choice:
        page.route(
            "**/runs/r1/answer",
            lambda route: route.fulfill(status=429, json={"detail": "실행 한도 초과"}),
            times=1,
        )
        submit.click()
        expect(card).to_contain_text("실행 한도 초과")
        expect(text).to_have_value(" 화요일 ")
        expect(submit).to_be_enabled()
    # 답변 저장과 최초 재조회가 모두 실패해도 POST를 자동 반복하지 않는다.
    failed = []

    def unavailable(route):
        failed.append(route.request.method)
        route.fulfill(status=503, json={"detail": "저장 미확인"})

    page.route("**/runs/r1/answer", unavailable, times=1)
    page.route("**/runs/r1", unavailable, times=1)
    submit.click()
    expect(card).to_contain_text("답변 접수 여부를 확인")
    expect(submit).to_be_disabled()
    expect(card).to_contain_text("아직 답변이 접수되지 않았습니다.")
    assert failed == ["POST", "GET"] and not answers
    if choice:
        expect(card.get_by_label("화요일")).to_be_checked()
    else:
        expect(text).to_have_value(" 화요일 ")
    expect(submit).to_be_enabled()
    submit.click()
    expect(card).to_have_count(0)
    expect(page.locator(".progress-preview")).to_contain_text("재개 중")
    expected = {"option_id": "b"} if choice else {"text": "화요일"}
    assert answers == [{"question_id": "q1", **expected}]


def test_generic_approval_card(playground):
    from playwright.sync_api import expect

    page, view, decisions = playground
    preview = ApprovalPreview(
        title="회의실 변경",
        fields=(ApprovalField(label="회의실", value="<b>B</b>", before="A"),),
        inputs=(ApprovalInput(key="memo", label="목적", max_length=20, required=True),),
        notice="예약 확정 전 내용을 확인하세요.",
        approve_label="변경 승인",
    )
    start(page, "회의실 변경")
    view.update(
        mode="mock",
        status="waiting_approval",
        progress_preview={"title": "승인 대기", "stage": "waiting_approval"},
        approval={
            "approval_id": "a1",
            "status": "pending",
            "expires_at": "2030-04-08T12:00:00Z",
            "action": {"tool_name": "move_room", "arguments": {"memo": "초안", "id": "hidden-id"}},
            "preview": preview.model_dump(mode="json"),
        },
    )
    event = {"run_id": "r1", "approval_id": "a1"}
    emit(page, "approval", event)
    card = page.locator(".approval-preview")
    expect(card).to_contain_text("변경 전 A")
    assert page.evaluate("({...localStorage})") == {"hearts-run": "r1"}
    page.evaluate("sessionStorage.removeItem('hearts-run')")
    reload_playground(page)
    expect(card).to_have_count(1)
    expect(card).to_contain_text("변경 후 <b>B</b>")
    expect(card).not_to_contain_text("hidden-id")
    memo = card.get_by_label("목적")
    expect(memo).to_have_value("초안")
    memo.fill("   ")
    approve = card.get_by_role("button", name="변경 승인")
    approve.click()
    assert not decisions
    memo.fill("팀 회의")
    with page.expect_response("**/runs/r1"):
        emit(page, "approval", event)
    expect(card).to_have_count(1)
    expect(memo).to_have_value("팀 회의")
    approve.click()
    expect(card).to_contain_text("승인함")
    expect(card).to_contain_text("팀 회의")
    expect(page.locator(".progress-preview")).to_contain_text("재개 중")
    assert decisions == [{"approval_id": "a1", "approve": True, "edits": {"memo": "팀 회의"}}]


@pytest.mark.parametrize(
    ("reason", "warning", "button", "approve"),
    [
        ("unconfirmed_decision", "취소했는지 확인할 수 없습니다", "확인 후 실행", True),
        ("unknown_outcome", "다시 실행하면 중복", "재시도 안 함", False),
        ("unknown_outcome", "다시 실행하면 중복", "재시도 승인", True),
    ],
)
def test_recovery_requires_new_explicit_decision(playground, reason, warning, button, approve):
    from playwright.sync_api import expect

    page, view, decisions = playground
    start(page, "회의실 변경")
    preview = ApprovalPreview(
        title="회의실 변경",
        fields=(ApprovalField(label="회의실", value="B", before="A"),),
        inputs=(ApprovalInput(key="memo", label="목적", max_length=20),),
        notice="예약 내용을 확인하세요.",
    )
    view.update(
        mode="mock",
        status="waiting_approval",
        approval={
            "approval_id": "old",
            "status": "pending",
            "expires_at": "2030-04-08T12:00:00Z",
            "action": {"tool_name": "move_room", "arguments": {"memo": "회의", "id": "hidden-id"}},
            "preview": preview.model_dump(mode="json"),
        },
    )
    emit(page, "approval", {"approval_id": "old"})
    card = page.locator(".approval-preview")
    expect(card.get_by_label("목적")).to_have_value("회의")
    view["approval"].update(approval_id="fresh", recovery_reason=reason)
    # SSE 재연결 중 새 승인안을 조회하면 이전 승인 버튼을 제거한다.
    page.evaluate("() => stream.onerror()")
    expect(card).to_have_count(1)
    expect(card.get_by_role("alert")).to_contain_text(warning)
    expect(card.locator("textarea")).to_have_count(0)
    reload_playground(page)
    with page.expect_response("**/runs/r1"):
        emit(page, "approval", {"approval_id": "fresh"})
    expect(card).to_have_count(1)
    expect(card.get_by_role("alert")).to_contain_text(warning)
    expect(card).to_contain_text("예약 내용을 확인하세요.")
    expect(card.get_by_text("회의", exact=True)).to_be_visible()
    expect(card).not_to_contain_text("hidden-id")
    assert page.evaluate("({...localStorage})") == {"hearts-run": "r1"}
    assert not decisions
    card.get_by_role("button", name=button, exact=True).click()
    expect(card).to_contain_text("승인함" if approve else "거절함")
    expect(card.get_by_role("button")).to_have_count(0)
    assert decisions == [{"approval_id": "fresh", "approve": approve}]


def test_stale_phone_decision_refreshes_without_redial(playground):
    from playwright.sync_api import expect

    page, view, decisions = playground
    start(page, "전화 요청")
    view.update(
        status="waiting_approval",
        approval={
            "approval_id": "old",
            "status": "pending",
            "expires_at": "2030-04-08T12:00:00Z",
            "action": {
                "tool_name": "make_phone_call",
                "operation_id": "c1",
                "arguments": {"phone_number": "020000000", "objective": "예약"},
            },
        },
    )
    emit(page, "approval", {"approval_id": "old"})
    card = page.locator(".approval-preview")
    dial = card.get_by_role("button", name="전화 걸기")
    expect(dial).to_be_visible()
    view["approval"].update(approval_id="fresh", recovery_reason="unknown_outcome")
    page.route("**/runs/r1/decision", lambda route: route.fulfill(status=409, json={}), times=1)
    dial.click()
    expect(card.get_by_role("alert")).to_contain_text("등록된 통화는 다시 걸지 않고 결과만 조회")
    expect(dial).to_have_count(0)
    assert not decisions
    card.get_by_role("button", name="재시도 안 함").click()
    expect(card).to_contain_text("거절함")
    assert decisions == [{"approval_id": "fresh", "approve": False}]


@pytest.mark.parametrize("restore_run", [True, False])
def test_reload_follows_an_active_call_once_after_run_cancellation(playground, restore_run):
    from playwright.sync_api import expect

    page, view, decisions = playground
    page.route(
        "**/config",
        lambda route: route.fulfill(
            json={"default_mode": "openai", "openai_model": "gpt-6-luna", "phone_enabled": True}
        ),
    )
    if restore_run:
        start(page, "전화 상태 확인")
        view.update(
            mode="mock",
            status="cancelled",
            message="실행 중지",
            approval={
                "approval_id": "a1",
                "status": "approved",
                "action": {"tool_name": "make_phone_call", "operation_id": "c1", "arguments": {}},
            },
        )
    page.evaluate("sessionStorage.setItem('hearts-call', 'c1')")
    requests = []

    def respond(route):
        requests.append((route.request.method, urlsplit(route.request.url).path))
        route.fulfill(
            json={
                "id": "c1",
                "approval": "consumed",
                "destination": "020000000",
                "details": {},
                "status": "CONNECTED",
                "finished": False,
            }
        )

    page.route("**/phone-calls/**", respond)
    reload_playground(page)
    expect(page.get_by_role("button", name="전화 끊기")).to_have_count(1)
    expect(page.locator("#wsTransport")).to_be_disabled()
    expect(page.locator("#llmGateway")).to_be_disabled()
    assert requests == [("GET", "/phone-calls/c1")]
    assert not decisions


def test_old_phone_draft_can_be_rejected_without_edits(playground):
    from playwright.sync_api import expect

    page, view, decisions = playground
    start(page, "전화 초안")
    view["approval"] = {
        "approval_id": "a2",
        "status": "pending",
        "expires_at": "2030-04-08T12:00:00Z",
        "action": {
            "tool_name": "make_phone_call",
            "arguments": {"phone_number": "020000000", "objective": "테스트"},
        },
    }
    emit(page, "approval", {"run_id": "r1", "approval_id": "a2"})
    card = page.locator(".approval-preview")
    expect(card).to_contain_text("요금")
    card.get_by_label("목적").fill("수정한 초안")
    card.get_by_role("button", name="취소").click()
    expect(card).to_contain_text("거절함")
    assert decisions == [{"approval_id": "a2", "approve": False}]


def test_hidden_browser_preview_resumes_from_last_frame_until_result(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    requests = []
    jpeg = page.evaluate("document.createElement('canvas').toDataURL('image/jpeg').split(',')[1]")

    def frame(route):
        requests.append(urlsplit(route.request.url).query)
        number = len(requests)
        route.fulfill(
            json={
                "status": "running",
                "frame": number,
                "jpeg": jpeg,
                "browser_progress": str(number),
            }
        )

    def hide(hidden):
        page.evaluate(
            """hidden => {
                Object.defineProperty(document, "hidden", {configurable:true, value:hidden});
                document.dispatchEvent(new Event("visibilitychange"));
            }""",
            hidden,
        )

    page.route("**/runs/r1?after=*", frame)
    start(page, "웹 탐색")
    page.clock.install(time="2026-01-01T00:00:00Z")
    page.clock.pause_at("2026-01-01T00:00:05Z")
    emit(
        page,
        "message",
        {"sequence": 1, "event_type": "tool_started", "call_index": 1, "tool_name": "browser_use"},
    )
    caption = page.locator("figure figcaption")
    expect(caption).to_have_text("1")
    hide(True)
    page.clock.run_for(7000)
    assert requests == ["after=0"]
    hide(False)
    expect(caption).to_have_text("2")
    page.clock.run_for(700)
    expect(caption).to_have_text("3")
    hide(True)
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "탐색 완료"})
    expect(page.locator(".answer")).to_have_text("탐색 완료")
    hide(False)
    page.clock.run_for(2100)
    expect(page.locator("figure")).to_have_count(0)
    assert requests == ["after=0", "after=1", "after=2"]
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]


def test_run_previews_and_cited_sources(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    view.update(
        task_preview={"title": "사용자 요청", "source": "user", "fields": []},
        progress_preview={"title": "준비 중", "stage": "preparing"},
    )
    start(page, "공개 자료 조회")
    progress = page.locator(".progress-preview")
    expect(progress).to_contain_text("준비 중")
    view["task_preview"]["fields"] = [{"label": "업무", "value": "웹 검색"}]
    view["progress_preview"] = {
        "title": "도구 실행",
        "stage": "tool",
        "fields": [{"label": "도구 1", "value": "웹 검색"}, {"label": "도구 2", "value": "조회"}],
    }
    emit(
        page,
        "message",
        {"sequence": 1, "event_type": "tool_started", "call_index": 1, "tool_name": "web_search"},
    )
    expect(progress.locator(".preview-field")).to_have_count(2)
    expect(page.locator(".task-preview")).to_contain_text("웹 검색")
    search = {"status": "ready", "sources": [{"title": "후보", "url": "https://unused.invalid/"}]}
    emit(page, "search", {"search": search})
    expect(page.locator(".search-state")).to_contain_text("검색 결과")
    source = {"title": "자료 <b>원문</b>", "url": "https://source.invalid/report"}
    emit(
        page,
        "result",
        {
            "run_id": "r1",
            "status": "completed",
            "message": "조회 답변",
            "task_preview": view["task_preview"],
            "result_preview": {
                "title": "답변 완료",
                "status": "completed",
                "fields": [
                    {"label": "웹 검색", "value": "성공", "outcome": "succeeded", "call_index": 1},
                    {
                        "label": "조회",
                        "value": "결과 미확인",
                        "outcome": "unknown",
                        "call_index": 2,
                    },
                ],
                "notice": "도구별 처리 결과를 확인해 주세요.",
            },
            "search": search,
            "preview_url": source["url"],
            "sources": [source, source, {"title": "제외", "url": "javascript:alert(0)"}],
        },
    )
    expect(progress).to_have_count(0)
    expect(page.locator(".search-state")).to_have_count(0)
    expect(page.locator(".answer")).to_have_text("조회 답변")
    expect(page.locator(".result-preview")).to_contain_text("결과 미확인")
    links = page.locator("#history a")
    expect(links).to_have_count(1)
    expect(links).to_have_attribute("href", source["url"])
    expect(links).to_have_attribute("rel", "noopener noreferrer")
    expect(links).to_contain_text(source["title"])
    assert page.evaluate(
        "document.querySelector('#messages').scrollWidth <= document.querySelector('#messages').clientWidth"
    )


def test_my_activity_only_shows_safe_fields_and_deletes_one_item(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    removed = []
    item = {
        "activity_id": "activity-1",
        "finished_at": "2026-01-01T08:00:00Z",
        "source": "user",
        "status": "completed",
        "last_approval": "approved",
        "actions": [{"kind": "전화 발신", "outcome": "unknown"}],
        "message": "synthetic-private",
    }

    def handle(route):
        if route.request.method == "DELETE":
            removed.append(urlsplit(route.request.url).path)
            return route.fulfill(status=204)
        route.fulfill(json={"items": [] if removed else [item], "has_more": False})

    page.route("**/runs/activities**", handle)
    page.get_by_role("button", name="내 활동").click()
    panel = page.get_by_role("dialog")
    expect(panel).to_contain_text("전화 발신 · 미확인")
    expect(panel).not_to_contain_text("synthetic-private")
    assert page.evaluate("document.body.scrollWidth <= innerWidth")
    page.once("dialog", lambda dialog: dialog.dismiss())
    panel.get_by_role("button", name="활동 삭제").click()
    assert not removed
    page.once("dialog", lambda dialog: dialog.accept())
    panel.get_by_role("button", name="활동 삭제").click()
    expect(panel).to_contain_text("표시할 활동이 없습니다")
    assert removed == ["/runs/activities/activity-1"]
    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(page.locator("#detail")).to_be_empty()


@pytest.fixture
def memories(playground):
    """기억이 켜진 가상 서버.

    failing은 처리하지 않고, lost는 처리한 뒤 503을 돌려준다. holding은 held를 부를 때까지 답하지 않는다.
    """
    page, _, _ = playground
    server = {
        "consent": {"agreed": False, "decided_at": None},
        "items": [],
        "sent": [],
        "failing": set(),
        "lost": set(),
        "holding": set(),
        "held": [],
        "refused": None,
    }
    unavailable = {"status": 503, "json": {"detail": "확인하지 못했습니다."}}

    def process(method, path, data):
        if path == "/runs/memory/sensitive-consent":
            if method == "PUT":
                agreed = data["agreed"]
                server["consent"] = {"agreed": agreed, "decided_at": "2026-12-29T01:00:00Z"}
                if not agreed:
                    server["items"] = [i for i in server["items"] if not i["sensitive"]]
            return {"json": server["consent"]}
        if method == "DELETE":
            left = [i for i in server["items"] if not path.endswith(i["memory_id"])]
            found = len(left) < len(server["items"])
            server["items"] = left
            return {"status": 204} if found else {"status": 404, "json": {}}
        if method == "PUT":
            for item in server["items"]:
                if path.endswith(item["memory_id"]):
                    if refused := server["refused"]:
                        return {"status": refused[0], "json": {"detail": refused[1]}}
                    day = item["text"].removeprefix(item["content"])
                    text = data["text"].strip()
                    item |= {
                        "memory_id": item["memory_id"] + "-edited",
                        "text": text + day,
                        "content": text,
                    }
                    return {"json": item}
            return {"status": 404, "json": {}}
        return {"json": {"items": server["items"]}}

    def handle(route):
        method = route.request.method
        path = urlsplit(route.request.url).path
        data = route.request.post_data_json
        if method != "GET":
            server["sent"].append((method, path, data))
        if (method, path) in server["failing"]:
            return route.fulfill(**unavailable)
        if (method, path) in server["holding"]:
            # 조회는 요청한 때의 값을 늦게 돌려주고, 변경은 답할 때 처리한다.
            reply = process(method, path, data) if method == "GET" else None
            server["held"].append(lambda: route.fulfill(**(reply or process(method, path, data))))
            return
        reply = process(method, path, data)
        route.fulfill(**(unavailable if (method, path) in server["lost"] else reply))

    page.route(
        "**/config",
        lambda route: route.fulfill(json={"default_mode": "mock", "memory_enabled": True}),
    )
    page.route("**/runs/memory**", handle)
    reload_playground(page)
    return page, server


def saved(memory_id, text, *, sensitive=False, expires_at=None):
    return {
        "memory_id": memory_id,
        "text": text,
        "content": text.split(" (2026")[0],
        "about_user": True,
        "sensitive": sensitive,
        "expires_at": expires_at,
    }


def test_sensitive_consent_is_informed_and_withdrawal_clears_the_list(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [
        saved("m1", "가상 알레르기", sensitive=True),
        saved("m2", "가상 취향"),
    ]
    consent = "/runs/memory/sensitive-consent"
    prompt = page.locator("#consentPrompt")
    prompt.click()
    panel = page.get_by_role("dialog")
    agree = panel.get_by_role("button", name="동의", exact=True)
    expect(agree).to_be_visible()
    for fact in ("목적", "항목", "보관 기간", "거부할 권리와 불이익"):
        expect(panel.get_by_text(fact, exact=True)).to_be_visible()
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    assert not server["sent"]

    server["failing"].add(("PUT", consent))
    agree.click()
    expect(panel).to_contain_text("선택을 저장했는지 확인하지 못했습니다")
    server["failing"].clear()
    agree.click()
    expect(panel).to_contain_text("동의함")
    expect(prompt).to_be_hidden()
    assert server["sent"] == [("PUT", consent, {"agreed": True})] * 2

    withdraw = panel.get_by_role("button", name="동의 철회")
    page.once("dialog", lambda dialog: dialog.dismiss())
    withdraw.click()
    assert len(server["sent"]) == 2
    page.once("dialog", lambda dialog: dialog.accept())
    withdraw.click()
    expect(panel).to_contain_text("동의하지 않음")
    expect(panel.locator("li")).to_have_count(1)
    expect(panel.locator("li")).to_contain_text("가상 취향")
    assert server["sent"][-1] == ("PUT", consent, {"agreed": False})
    # 거절도 선택이다. 다시 열 때마다 권하지 않는다.
    reload_playground(page)
    page.get_by_role("button", name="기억", exact=True).click()
    expect(panel).to_contain_text("동의하지 않음")
    expect(prompt).to_be_hidden()


def test_lost_consent_response_shows_what_the_server_stored(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["lost"].add(("PUT", "/runs/memory/sensitive-consent"))
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    panel.get_by_role("button", name="동의", exact=True).click()
    expect(panel).to_contain_text("선택을 저장했는지 확인하지 못했습니다")
    expect(panel).to_contain_text("동의함")
    expect(page.locator("#consentPrompt")).to_be_hidden()
    panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("동의하지 않음 ·")
    expect(panel.get_by_role("button", name="동의 철회")).to_have_count(0)


def test_withdrawn_memories_never_reappear_while_requests_are_pending(memories):
    from playwright.sync_api import expect

    page, server = memories
    consent = ("PUT", "/runs/memory/sensitive-consent")
    listing = ("GET", "/runs/memory")
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True), saved("m2", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    opener = page.get_by_role("button", name="기억", exact=True)
    opener.click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    expect(rows).to_have_count(2)

    # 철회를 보낸 뒤 창을 닫았다가 응답 전에 다시 연다.
    server["holding"].add(consent)
    with page.expect_request("**/sensitive-consent"):
        panel.get_by_role("button", name="동의 철회").click()
    # 응답을 기다리는 동안에도 지우는 중인 글과 예전 선택을 보여 주지 않는다.
    expect(rows).to_have_count(0)
    expect(panel).not_to_contain_text("동의함")
    page.keyboard.press("Escape")
    opener.click()
    expect(panel).to_contain_text("동의 여부를 불러오는 중입니다")
    page.wait_for_timeout(200)
    expect(panel).not_to_contain_text("동의함")
    expect(rows).to_have_count(0)
    server["held"].pop()()
    expect(panel).to_contain_text("동의하지 않음 ·")
    expect(rows).to_have_count(1)

    # 새 목록이 늦게 와도 지운 글을 남겨 두지 않는다.
    server["holding"].clear()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    page.keyboard.press("Escape")
    opener.click()
    expect(rows).to_have_count(1)
    server["holding"].add(listing)
    with page.expect_request("**/runs/memory"):
        panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("민감정보는 남아 있지 않습니다")
    expect(panel).not_to_contain_text("가상 알레르기")
    server["held"].pop()()
    expect(panel).to_contain_text("저장된 기억이 없습니다")


def test_list_requested_before_withdrawal_is_ignored_when_it_arrives_late(memories):
    from playwright.sync_api import expect

    page, server = memories
    listing = ("GET", "/runs/memory")
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True), saved("m2", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    server["holding"].add(listing)
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    withdraw = panel.get_by_role("button", name="동의 철회")
    expect(withdraw).to_be_visible()
    page.wait_for_timeout(100)
    server["holding"].clear()
    withdraw.click()
    expect(panel.locator("li")).to_have_count(1)
    with page.expect_response("**/runs/memory"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(panel.locator("li")).to_have_count(1)
    expect(panel).not_to_contain_text("가상 알레르기")


def test_unanswered_delete_does_not_block_the_screen_forever(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 취향")]
    page.on("dialog", lambda dialog: dialog.accept())
    opener = page.get_by_role("button", name="기억", exact=True)
    opener.click()
    panel = page.get_by_role("dialog")
    expect(panel.locator("li")).to_have_count(1)
    # 제한 시간을 기다리지 않고 시험이 정한 때에 끝낸다.
    page.evaluate("""() => {
      window.limits = [];
      AbortSignal.timeout = ms => {
        const limit = new AbortController();
        window.limits.push([ms, limit]);
        return limit.signal;
      };
    }""")
    server["holding"].add(("DELETE", "/runs/memory/m1"))
    with page.expect_request("**/runs/memory/m1"):
        panel.locator("li").get_by_role("button", name="삭제").click()
    page.keyboard.press("Escape")
    opener.click()
    expect(panel).to_contain_text("동의 여부를 불러오는 중입니다")
    # 서버가 변경을 끝낼 수 있는 시간(약 55초)보다 먼저 포기하면 다시 읽은 목록이 틀릴 수 있다.
    assert page.evaluate("limits.length === 1 && limits[0][0] > 60000")
    page.evaluate("limits[0][1].abort()")
    expect(panel.get_by_role("button", name="동의", exact=True)).to_be_visible()
    expect(panel.locator("li")).to_have_count(1)


def test_unknown_consent_is_not_described_as_shown(memories):
    from playwright.sync_api import expect

    page, server = memories
    consent = "/runs/memory/sensitive-consent"
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    agree = panel.get_by_role("button", name="동의", exact=True)
    expect(agree).to_be_visible()
    server["lost"].update({("PUT", consent), ("GET", consent)})
    agree.click()
    expect(panel).to_contain_text("'다시 시도'를 눌러 현재 상태를 확인해 주세요")
    expect(panel).not_to_contain_text("위에 표시된")
    server["lost"].clear()
    panel.get_by_role("button", name="다시 시도").click()
    expect(panel).to_contain_text("동의함")


def test_stale_answer_does_not_ask_again_after_a_choice_in_another_tab(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["holding"].add(("GET", "/runs/memory/sensitive-consent"))
    with page.expect_request("**/sensitive-consent"):
        reload_playground(page)
    page.wait_for_timeout(100)
    server["holding"].clear()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-29T01:00:00Z"}
    page.get_by_role("button", name="기억", exact=True).click()
    expect(page.get_by_role("dialog")).to_contain_text("동의함")
    with page.expect_response("**/sensitive-consent"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(page.locator("#consentPrompt")).to_be_hidden()


def test_failed_delete_is_not_reported_after_withdrawal_removed_the_memory(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["consent"] = {"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    page.on("dialog", lambda dialog: dialog.accept())
    deletes = []
    page.route("**/runs/memory/m1", deletes.append)
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    with page.expect_request("**/runs/memory/m1"):
        panel.locator("li").get_by_role("button", name="삭제").click()
    panel.get_by_role("button", name="동의 철회").click()
    expect(panel).to_contain_text("민감정보는 남아 있지 않습니다")
    deletes.pop().fulfill(status=503, json={})
    expect(panel).to_contain_text("저장된 기억이 없습니다")
    expect(panel).not_to_contain_text("지웠는지 확인하지 못했습니다")


def test_refusal_does_not_erase_memories_agreed_to_in_another_tab(memories):
    from playwright.sync_api import expect

    page, server = memories
    page.locator("#consentPrompt").click()
    panel = page.get_by_role("dialog")
    refuse = panel.get_by_role("button", name="동의하지 않음")
    expect(refuse).to_be_visible()
    server["consent"] = {"agreed": True, "decided_at": "2026-12-29T01:00:00Z"}
    server["items"] = [saved("m1", "가상 알레르기", sensitive=True)]
    refuse.click()
    expect(panel).to_contain_text("다른 화면에서 이미 동의했습니다")
    expect(panel.locator("li")).to_have_count(1)
    assert not server["sent"]


def test_late_startup_answer_does_not_ask_for_consent_again(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["holding"].add(("GET", "/runs/memory/sensitive-consent"))
    with page.expect_request("**/sensitive-consent"):
        reload_playground(page)
    page.wait_for_timeout(100)
    server["holding"].clear()
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    panel.get_by_role("button", name="동의", exact=True).click()
    expect(panel).to_contain_text("동의함")
    with page.expect_response("**/sensitive-consent"):
        server["held"].pop()()
    page.wait_for_timeout(100)
    expect(page.locator("#consentPrompt")).to_be_hidden()


@pytest.mark.parametrize("timezone", ["Asia/Seoul", "Pacific/Auckland"])
def test_expiry_shows_the_last_day_in_seoul(memories, timezone):
    from playwright.sync_api import expect

    page, server = memories
    page.context.new_cdp_session(page).send(
        "Emulation.setTimezoneOverride", {"timezoneId": timezone}
    )
    # 서울 시간 1월 4일 0시에 끝나므로 마지막 날은 3일이다.
    server["items"] = [saved("m1", "가상 일정", expires_at="2027-01-03T15:00:00Z")]
    page.get_by_role("button", name="기억", exact=True).click()
    expect(page.get_by_role("dialog").locator("li")).to_contain_text("2027. 1. 3.까지")


def test_memories_show_plain_text_and_delete_only_after_confirmation(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [
        saved("m1", "<b>가상</b> 일정"),
        saved("m2", "가" * 300),
        saved("m3", "이미 지운 기억"),
    ]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    expect(rows).to_have_count(3)
    expect(rows.first).to_contain_text("<b>가상</b> 일정")
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")

    remove = rows.first.get_by_role("button", name="삭제")
    page.once("dialog", lambda dialog: dialog.dismiss())
    remove.click()
    assert not server["sent"]
    page.on("dialog", lambda dialog: dialog.accept())
    server["failing"].add(("DELETE", "/runs/memory/m1"))
    remove.click()
    expect(panel).to_contain_text("지웠는지 확인하지 못했습니다")
    expect(rows).to_have_count(3)
    server["failing"].clear()
    remove.click()
    expect(rows).to_have_count(2)
    expect(rows.first.get_by_role("button", name="삭제")).to_be_focused()
    # 다른 탭에서 먼저 지웠으면 404가 온다.
    server["items"] = server["items"][:1]
    rows.last.get_by_role("button", name="삭제").click()
    expect(rows).to_have_count(1)
    rows.last.get_by_role("button", name="삭제").click()
    expect(panel).to_contain_text("저장된 기억이 없습니다")
    assert not server["items"]


def test_memory_is_edited_in_place(memories):
    from playwright.sync_api import expect

    page, server = memories
    day = " (2026-12-24 목요일에 한 말)"
    server["items"] = [saved("m1", "<b>가상</b> 일정" + day), saved("m2", "가상 취향")]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    rows.first.get_by_role("button", name="고치기").click()
    text = panel.get_by_label("고칠 글")
    # 날짜는 서버가 다시 붙이므로 입력란에 넣지 않는다.
    expect(text).to_have_value("<b>가상</b> 일정")
    expect(text).to_be_focused()
    expect(rows.first).to_contain_text("되돌릴 수 없습니다")
    save = panel.get_by_role("button", name="저장", exact=True)
    expect(save).to_be_disabled()
    text.fill("   ")
    expect(save).to_be_disabled()
    panel.get_by_role("button", name="취소").click()
    expect(rows.first.get_by_role("button", name="고치기")).to_be_focused()
    assert not server["sent"]

    rows.first.get_by_role("button", name="고치기").click()
    text.fill("<i>바꾼</i> 일정")
    # 저장하지 못한 이유를 보여 주고 쓰던 글을 남긴다.
    server["refused"] = (409, "민감정보 기억에 동의한 뒤 다시 저장해 주세요.")
    save.click()
    expect(rows.first).to_contain_text("동의한 뒤 다시 저장해 주세요")
    expect(text).to_have_value("<i>바꾼</i> 일정")
    expect(text).to_be_focused()
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    server["refused"] = None
    save.click()
    expect(rows.first).to_contain_text("<i>바꾼</i> 일정" + day)
    expect(rows).to_have_count(2)
    expect(panel).to_contain_text("기억을 고쳤습니다")
    expect(rows.first.get_by_role("button", name="고치기")).to_be_focused()
    # 고친 뒤 바뀐 ID로 다시 고친다.
    rows.first.get_by_role("button", name="고치기").click()
    text.fill("또 바꾼 일정")
    save.click()
    expect(rows.first).to_contain_text("또 바꾼 일정")


def test_unconfirmed_edit_is_not_reported_as_saved_or_refused(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 일정"), saved("m2", "가상 취향")]
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    rows = panel.locator("li")
    rows.first.get_by_role("button", name="고치기").click()
    panel.get_by_label("고칠 글").fill("바꾼 일정")
    save = panel.get_by_role("button", name="저장", exact=True)

    def lose(route):
        # 서버에는 저장됐지만 응답을 받지 못했다.
        server["items"][0] = saved("m9", "바꾼 일정")
        route.abort()

    page.route("**/runs/memory/m1", lose)
    save.click()
    expect(rows.first).to_contain_text("고쳤는지 확인하지 못했습니다")
    page.unroute("**/runs/memory/m1", lose)
    # 다시 저장하면 서버에 실제로 남은 목록을 보여 준다.
    save.click()
    expect(panel).to_contain_text("이미 고쳤거나 지웠거나")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("바꾼 일정")
    expect(panel.get_by_label("고칠 글")).to_have_count(0)


def test_memories_are_read_only_while_the_server_does_not_remember(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 일정")]
    page.route(
        "**/config",
        lambda route: route.fulfill(json={"default_mode": "mock", "memory_enabled": False}),
    )
    reload_playground(page)
    page.get_by_role("button", name="기억", exact=True).click()
    row = page.get_by_role("dialog").locator("li")
    expect(row.get_by_role("button", name="삭제")).to_be_visible()
    expect(row.get_by_role("button", name="고치기")).to_have_count(0)


def test_failed_memory_list_is_not_shown_as_empty(memories):
    from playwright.sync_api import expect

    page, server = memories
    server["items"] = [saved("m1", "가상 취향")]
    server["failing"].add(("GET", "/runs/memory"))
    page.get_by_role("button", name="기억", exact=True).click()
    panel = page.get_by_role("dialog")
    expect(panel).to_contain_text("기억을 불러오지 못했습니다")
    expect(panel).not_to_contain_text("저장된 기억이 없습니다")
    server["failing"].clear()
    panel.get_by_role("button", name="다시 시도").click()
    expect(panel.locator("li")).to_have_count(1)


@pytest.mark.parametrize(
    ("viewer", "team", "path"),
    [
        ("member", False, "/runs/usage?days="),
        ("reader", False, "/runs/usage?days="),
        ("reader", True, "/runs/usage/team?days="),
        ("admin", True, "/admin/developer/keys?usage_days="),
    ],
)
def test_key_usage_dialog(playground, viewer, team, path):
    from playwright.sync_api import expect

    page, _, _ = playground
    origin = "https://playground.example.invalid"
    admin = viewer == "admin"
    base = "/admin" if admin else ""
    config = dict(
        default_mode="mock",
        shared=True,
        web_session=not admin,
        developer_keys=admin,
        team_usage=viewer == "reader",
        tools=[],
        system_prompt="테스트",
        max_model_calls=2,
        max_tool_calls=1,
    )
    total = dict(
        requests=2,
        retries=1,
        input_tokens=1000,
        output_tokens=400,
        total_tokens=1400,
        cache_read_tokens=500,
        cache_write_tokens=0,
        estimated_cost_usd=0.002525,
        cache_savings_usd=0.000475,
        missing_usage_requests=0,
        unpriced_requests=0,
    )
    report = dict(
        start_date="2026-01-01",
        end_date="2026-01-30",
        persistent=True,
        total=total,
        models=[dict(model_id="gpt-6.1-terra", **total)],
        daily_budget=dict(
            limit_usd=0.0025,
            spent_usd=0.002,
            reserved_usd=0.0001,
            remaining_usd=0.0004,
            status="warning",
        ),
        # 응답에 실려 오더라도 관리자 화면에만 표시한다.
        background_daily_budget=dict(
            limit_usd=0.0012,
            spent_usd=0.0004,
            reserved_usd=0.0001,
            remaining_usd=0.0007,
            status="ok",
        ),
    )
    if team:
        key_id = "12345678-test" if admin else "12345678"
        report["keys"] = [dict(developer="개발자", id=key_id, usage=total)]
        if not admin:
            report.pop("daily_budget")
    if admin:
        report["keys"][0]["daily_budget"] = dict(
            limit_usd=0, spent_usd=0, reserved_usd=0, remaining_usd=0, status="exhausted"
        )
        page.route("**/admin/", lambda route: route.fulfill(path=WEB / "index.html"))
    page.route("**" + base + "/config", lambda route: route.fulfill(json=config))
    page.route(origin + path + "30", lambda route: route.fulfill(json=report))
    page.route(
        origin + path + "7",
        lambda route: route.fulfill(
            json=report
            | {
                "total": dict(
                    total,
                    estimated_cost_usd=None,
                    unpriced_requests=1,
                    known_cost_usd=0.001,
                    missing_usage_requests=1,
                )
            }
        ),
    )
    page.route(
        origin + path + "1", lambda route: route.fulfill(status=503, json={"detail": "조회 실패"})
    )
    page.goto(origin + base + "/")
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    personal = page.get_by_role("button", name="내 API 키 사용량")
    shared = page.get_by_role("button", name="팀 API 키 사용량")
    expect(personal).to_have_count(int(not admin))
    expect(page.get_by_role("button", name="개선용 사용 기록")).to_have_count(int(not admin))
    expect(shared).to_have_count(int(viewer != "member"))
    expect(page.get_by_role("button", name="팀 API 키 관리")).to_have_count(int(admin))
    with page.expect_request(origin + path + "30") as request:
        (shared if team else personal).click()
    assert request.value.method == "GET"
    panel = page.locator(".usage-report")
    expect(panel).to_contain_text("1,400")
    expect(panel).to_contain_text("gpt-6.1-terra")
    expect(panel).to_contain_text("캐시 절감 $0.000475")
    expect(panel.get_by_text("개발자 · 12345678", exact=True)).to_have_count(int(team))
    budget = panel.locator(".daily-budget").first
    if team and not admin:
        expect(budget).to_have_count(0)
    else:
        expect(budget).to_contain_text(("서버 전체" if admin else "내 API 키") + " · 오늘 예산")
        expect(budget).to_contain_text("한도 $0.0025 · 사용 $0.002 · 예약 $0.0001 · 잔액 $0.0004")
        expect(budget).to_contain_text("80% 이상")
    background = panel.locator(".daily-budget").filter(has_text="백그라운드 · 오늘 예산")
    if admin:
        expect(panel.locator(".usage-summary")).to_contain_text("개인 키 합산 예상 비용")
        expect(panel.locator(".daily-budget").nth(1)).to_contain_text("백그라운드 · 오늘 예산")
        expect(background).to_contain_text(
            "한도 $0.0012 · 사용 $0.0004 · 예약 $0.0001 · 잔액 $0.0007"
        )
        expect(background).to_contain_text("서버 전체 예산에 포함")
        expect(background).to_contain_text("최대 $0.0004")
        expect(panel.locator(".usage-item .daily-budget")).to_contain_text("오늘 한도 도달")
    else:
        expect(background).to_have_count(0)
        expect(panel).not_to_contain_text("서버 전체")
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    panel.get_by_role("button", name="최근 7일").click()
    expect(panel).to_contain_text("비용 미확인 1건")
    if admin or not team:
        expect(budget).to_contain_text("잔액 $0.0004")
    if admin:
        expect(background).to_contain_text("잔액 $0.0007")
    panel.get_by_role("button", name="오늘").click()
    expect(panel).to_contain_text("조회 실패")
    expect(panel.locator(".usage-summary, .usage-item, .daily-budget")).to_have_count(0)

    if admin:
        report.pop("daily_budget")
        report["background_daily_budget"].update(
            spent_usd=0.0012, reserved_usd=0, remaining_usd=0, status="exhausted"
        )
        panel.get_by_role("button", name="최근 30일").click()
        expect(background).to_contain_text("추가 백그라운드 모델 호출이 차단됩니다.")
        expect(background).not_to_contain_text("서버 전체")
        report["background_daily_budget"].update(limit_usd=0, spent_usd=0)
        panel.get_by_role("button", name="최근 7일").click()
        expect(background).to_contain_text("백그라운드 모델 호출이 꺼져 있습니다.")
        expect(background).not_to_contain_text("오늘 한도 도달")
        report.pop("background_daily_budget")
        panel.get_by_role("button", name="최근 30일").click()
        expect(panel).to_contain_text("1,400")
        expect(background).to_have_count(0)


METRICS = "https://playground.example.invalid/runs/metrics?days="


def metric_step(step, label, area, **values):
    return (
        dict(
            step=step,
            label=label,
            area=area,
            calls=40,
            failed=0,
            cancelled=0,
            unfinished=0,
            untimed=0,
            statuses={"completed": 40},
            errors={},
            outcomes={},
            p50_ms=900.0,
            p95_ms=2300.0,
            self_p50_ms=900.0,
            self_p95_ms=2300.0,
            self_total_ms=40000.0,
            share=0.2,
            usage=None,
            daily=[],
        )
        | values
    )


def metrics_report():
    usage = dict(
        sent=121,
        retries=2,
        held=1,
        input_tokens=512000,
        output_tokens=18000,
        input_p50=4100.0,
        known_cost_usd=0.41,
        missing_usage=1,
        missing_cost=1,
        wait_ms=1200.0,
        sdk_ms=98000.0,
        models={"gpt-6.1-terra": 110, "gpt-6-luna": 11},
    )
    return dict(
        start_date="2026-01-01",
        end_date="2026-01-07",
        first_date="2026-01-03",
        persistent=False,
        release="pr-305",
        priorities=[
            dict(
                step="tool.browser_use",
                label="웹 탐색",
                area="Interaction",
                text="실패율 3% → 28%, 1월 6일부터",
                suspects=["pr-301", "pr-300", "pr-299", "pr-298"],
                outside=True,
                alongside=None,
            )
        ],
        changes=[
            dict(
                step="tool.browser_use",
                label="웹 탐색",
                area="Interaction",
                metric="failed",
                worse=True,
                ongoing=True,
                before=0.03,
                after=0.28,
                before_count=61,
                after_count=34,
                text="실패율 3% → 28%",
                since="2026-01-06",
                alongside="대화 판단 모델 요청당 입력 5,200토큰 → 3,900토큰",
                suspects=[
                    dict(release="pr-301", previous="pr-299"),
                    dict(release="sha-0123456789ab", previous="pr-301"),
                    dict(release="<b>custom</b>", previous=None),
                    dict(release="pr-304", previous="pr-303"),
                    dict(release="pr-305", previous="pr-304"),
                ],
                outside=False,
            ),
            dict(
                step="llm.agent",
                label="대화 판단 모델",
                area="Runtime",
                metric="time",
                worse=False,
                ongoing=False,
                before=1700.0,
                after=800.0,
                before_count=50,
                after_count=40,
                text="걸린 시간 1.7초 → 0.8초",
                since="2026-01-04",
                alongside=None,
                suspects=[],
                outside=True,
            ),
        ],
        steps=[
            metric_step(
                "llm.agent",
                "대화 판단 모델",
                "Runtime",
                calls=120,
                failed=3,
                cancelled=1,
                unfinished=4,
                untimed=2,
                statuses={"completed": 116, "failed": 3, "cancelled": 1, "new_status": 1},
                errors={"TIMEOUT": 2, "NEW_CODE": 1},
                p50_ms=812.0,
                self_total_ms=104210.0,
                share=0.6,
                usage=usage,
                daily=[
                    dict(day="2026-01-05", calls=20, failed=1, p50_ms=790.0),
                    dict(day="2026-01-06", calls=100, failed=2, p50_ms=None),
                ],
            ),
            metric_step(
                "tool.browser_use",
                "웹 탐색",
                "Interaction",
                failed=11,
                statuses={"completed": 29, "failed": 11},
                errors={"unknown": 11},
                outcomes={"succeeded": 25, "partial": 4},
                p50_ms=95000.0,
                p95_ms=120000.0,
                self_p50_ms=None,
                self_p95_ms=None,
                self_total_ms=60000.0,
                share=0.35,
                daily=[dict(day="2026-01-06", calls=40, failed=11, p50_ms=95000.0)],
            ),
            metric_step(
                "llm.memory_extract",
                "기억 추출 모델",
                "Memory",
                self_total_ms=5000.0,
                share=0.05,
                usage=usage
                | dict(
                    sent=3,
                    input_tokens=0,
                    output_tokens=0,
                    input_p50=None,
                    known_cost_usd=0,
                    missing_usage=3,
                    missing_cost=3,
                    models={"gpt-6-luna": 3},
                ),
            ),
            metric_step("approval", "사용자 승인", "Interaction", self_total_ms=None, share=None),
            metric_step(
                "checkpoint",
                "실행 상태 저장",
                "Runtime",
                calls=None,
                failed=5,
                statuses={"failed": 5},
                errors={"SAVE_FAILED": 5},
                p50_ms=None,
                p95_ms=None,
                self_p50_ms=None,
                self_p95_ms=None,
                self_total_ms=None,
                share=None,
            ),
        ],
    )


def open_metrics(page):
    page.route(
        "**/config",
        lambda route: route.fulfill(
            json=dict(
                default_mode="mock",
                shared=True,
                web_session=True,
                tools=[],
                system_prompt="테스트",
                max_model_calls=2,
                max_tool_calls=1,
            )
        ),
    )
    reload_playground(page)
    page.locator("#settings").click()
    page.get_by_role("button", name="기능별 병목").click()
    return page.locator(".metrics-report")


def test_metrics_shows_changes_and_unknowns_with_release_links(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.route(METRICS + "7", lambda route: route.fulfill(json=metrics_report()))
    panel = open_metrics(page)
    status = panel.locator(".metrics-status")
    expect(status).to_contain_text("1월 1일 – 1월 7일 · 지금 켜진 배포 #305")
    expect(status).to_contain_text("1월 3일부터 모은 기록")
    expect(status).to_contain_text("서버를 다시 시작하면 사라져요")
    first = panel.locator(".metrics-priorities li")
    expect(first).to_contain_text("실패율 3% → 28%, 1월 6일부터")
    expect(first).to_contain_text("원인 후보 #301, #300, #299 · 외부 서비스나 사용 방식")
    fourth = first.get_by_text("#298")
    expect(fourth).to_be_hidden()
    first.get_by_text("나머지 후보 1개").press("Enter")
    expect(fourth).to_be_visible()
    pulls = "https://github.com/Hearts-Team/Iris-Server/pull/"
    link = first.get_by_role("link", name="#301")
    expect(link).to_have_attribute("href", pulls + "301")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noreferrer")

    worse, better = panel.locator(".metrics-changes li").all()
    expect(worse).to_contain_text("나빠짐")
    expect(worse).to_contain_text("1월 6일부터")
    expect(worse).to_contain_text("원인 후보 #301 (직전 배포 #299 다음)")
    expect(worse.get_by_role("link", name="0123456789ab")).to_have_attribute(
        "href", "https://github.com/Hearts-Team/Iris-Server/commit/0123456789ab"
    )
    # 형식이 다른 배포 이름은 링크나 태그로 만들지 않는다.
    expect(worse).to_contain_text("<b>custom</b>나머지 후보 2개")
    expect(worse.locator("a:visible")).to_have_count(4)
    expect(worse.locator("details a")).to_have_count(4)
    expect(worse).to_contain_text("같은 배포에서 좋아진 점: 대화 판단 모델 요청당 입력")
    expect(worse).not_to_contain_text("외부 서비스")
    expect(better).to_contain_text("좋아짐")
    expect(better).to_contain_text("지난 변화")
    expect(better).to_contain_text("이때 바뀐 배포가 없어요")
    expect(better).not_to_contain_text("원인 후보")

    browsing = panel.locator(".metrics-steps details[open]")
    expect(browsing).to_have_count(0)
    first.get_by_role("button", name="웹 탐색 근거 보기").press("Enter")
    expect(browsing).to_have_count(1)
    expect(browsing.locator("summary")).to_be_focused()
    expect(browsing).to_contain_text("전체 시간중앙값 1.6분 · p95 2분")
    expect(browsing).to_contain_text("자체 시간중앙값 미확인 · p95 미확인")
    expect(browsing).to_contain_text("실패 11회 (27.5%)")
    expect(browsing).to_contain_text("원인 미확인 (unknown) 11회")
    expect(browsing).to_contain_text("성공 25회 · 부분 성공 4회")
    expect(browsing.locator(".metrics-days")).to_have_count(0)
    expect(panel.locator(".metrics-help")).to_contain_text("Mock 실행은 뺀 수치")
    expect(panel.get_by_role("link", name="사용법 문서")).to_have_attribute(
        "href", "https://github.com/Hearts-Team/Iris-Server/blob/dev/docs/team-metrics.md"
    )


def test_metrics_sorts_steps_and_keeps_opened_details(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.route(METRICS + "7", lambda route: route.fulfill(json=metrics_report()))
    panel = open_metrics(page)
    names = panel.locator(".metrics-steps summary strong")
    expect(names).to_have_text(
        ["대화 판단 모델", "웹 탐색", "기억 추출 모델", "사용자 승인", "실행 상태 저장"]
    )

    def step(label):
        return panel.locator("details").filter(has=page.get_by_text(label, exact=True))

    agent = step("대화 판단 모델")
    expect(agent.locator(".metrics-value")).to_have_text("1.7분 · 60%")
    # 시간을 모르는 단계는 0으로 적거나 막대를 그리지 않는다.
    expect(step("사용자 승인").locator(".metrics-value")).to_have_text("미확인")
    expect(step("사용자 승인").locator("summary .metrics-bar")).to_have_count(0)
    agent.locator("summary").press("Enter")
    for text in (
        "호출120회 · 실패 3회 (2.5%) · 취소 1회",
        "new_status 1회",
        "시간 초과 (TIMEOUT) 2회 · NEW_CODE 1회",
        "121회 · 재시도 2회 · 보내기 전에 멈춤 1회",
        "gpt-6.1-terra 110회 · gpt-6-luna 11회",
        "입력 512,000 이상 · 출력 18,000 이상 · 전송당 입력 중앙값 4,100",
        "$0.41 이상",
        "합계 1.2초 · 모델 응답 시간 합계 1.6분",
        "끝을 확인하지 못한 호출 4회 · 시간을 모르는 호출 2회 · 토큰 1회 · 비용 1회",
    ):
        expect(agent).to_contain_text(text)
    days = agent.locator(".metrics-days tbody tr")
    expect(days).to_have_count(2)
    expect(days.nth(1)).to_contain_text("1월 6일100회 · 실패 2회미확인")

    panel.get_by_role("button", name="실패", exact=True).click()
    expect(names).to_have_text(
        ["웹 탐색", "실행 상태 저장", "대화 판단 모델", "기억 추출 모델", "사용자 승인"]
    )
    expect(step("웹 탐색").locator(".metrics-value")).to_have_text("40회 중 11회")
    saving = step("실행 상태 저장")
    expect(saving.locator(".metrics-value")).to_have_text("실패 5회")
    expect(agent).to_have_attribute("open", "")
    saving.locator("summary").click()
    expect(saving).to_contain_text("전체 횟수와 시간은 알 수 없어요")
    expect(saving).not_to_contain_text("중앙값")

    panel.get_by_role("button", name="비용", exact=True).click()
    expect(names.first).to_have_text("대화 판단 모델")
    memory = step("기억 추출 모델")
    expect(memory.locator(".metrics-value")).to_have_text("미확인")
    expect(memory.locator("summary .metrics-bar")).to_have_count(0)
    memory.locator("summary").click()
    expect(memory).to_contain_text("입력 미확인 · 출력 미확인 · 전송당 입력 중앙값 미확인")
    expect(step("웹 탐색").locator(".metrics-value")).to_have_text("해당 없음")


def test_metrics_explains_empty_and_failed_responses(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    empty = dict(
        start_date="2026-01-01",
        end_date="2026-01-07",
        first_date=None,
        persistent=True,
        release=None,
        priorities=[],
        changes=[],
        steps=[],
    )
    page.route(METRICS + "7", lambda route: route.fulfill(json=empty))
    page.route(
        METRICS + "1",
        lambda route: route.fulfill(status=503, json={"detail": "기능별 수치를 읽지 못했습니다."}),
    )
    quiet = metrics_report() | dict(priorities=[], changes=[])
    page.route(METRICS + "30", lambda route: route.fulfill(json=quiet))
    panel = open_metrics(page)
    expect(panel).to_contain_text("Mock이 아닌 모델로 메시지를 한 번 보내 보면 여기에 나타나요")
    expect(panel).to_contain_text("지금 켜진 배포 미확인")
    expect(panel).not_to_contain_text("부터 모은 기록")
    expect(panel.locator("section")).to_have_count(0)
    panel.get_by_role("button", name="오늘").click()
    expect(panel).to_contain_text("기능별 수치를 읽지 못했습니다.")
    expect(panel).not_to_contain_text("Mock")
    panel.get_by_role("button", name="최근 30일").click()
    expect(panel).to_contain_text("지금 먼저 고칠 곳은 찾지 못했어요. 기록이 적으면")
    expect(panel).to_contain_text("뚜렷한 변화가 없어요")
    expect(panel.locator("details")).to_have_count(5)


def test_metrics_ignores_an_earlier_response_that_arrives_late(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    held = []
    page.route(METRICS + "7", held.append)
    latest = metrics_report() | dict(release="pr-400")
    page.route(METRICS + "30", lambda route: route.fulfill(json=latest))
    with page.expect_request(METRICS + "7"):
        panel = open_metrics(page)
    expect(panel).to_contain_text("불러오는 중")
    panel.get_by_role("button", name="최근 30일").click()
    expect(panel.locator(".metrics-status")).to_contain_text("#400")
    with page.expect_response(METRICS + "7") as response:
        held[0].fulfill(json=metrics_report())
    response.value.finished()
    page.evaluate("() => new Promise(resolve => setTimeout(resolve))")
    expect(panel.locator(".metrics-status")).to_contain_text("#400")
    expect(panel.locator(".metrics-status")).not_to_contain_text("#305")
    expect(panel.get_by_role("button", name="최근 30일")).to_have_attribute("aria-pressed", "true")


def test_metrics_fits_a_phone_without_widening_other_dialogs(playground):
    page, _, _ = playground
    report = metrics_report()
    report["steps"][0]["errors"]["A_VERY_LONG_ERROR_CODE_" * 4] = 1
    page.route(METRICS + "7", lambda route: route.fulfill(json=report))
    panel = open_metrics(page)
    panel.locator("details").first.wait_for()
    panel.locator("details").evaluate_all("rows => rows.forEach(row => { row.open = true; })")
    fits = "element => element.scrollWidth <= element.clientWidth"
    assert page.viewport_size["width"] == 390
    assert page.locator("dialog").evaluate(fits)
    assert page.locator("html").evaluate(fits)
    assert panel.locator("td, th").evaluate_all(
        "cells => cells.every(cell => cell.scrollWidth <= cell.clientWidth)"
    )
    page.set_viewport_size({"width": 1280, "height": 900})
    assert page.locator("dialog").bounding_box()["width"] == 760
    page.locator("#close").click()
    page.locator("#settings").click()
    assert page.locator("dialog").bounding_box()["width"] == 580


@pytest.fixture
def web_record_consent(playground):
    page, _, _ = playground
    calls, replies = [], []
    config = dict(
        default_mode="mock", shared=True, web_session=True, tools=[], memory_enabled=False
    )

    def respond(route):
        request = route.request
        calls.append((request.method, request.post_data_json if request.post_data else None))
        route.fulfill(**replies.pop(0))

    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("https://playground.example.invalid/runs/record-consent", respond)
    page.reload()
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    assert calls == []
    return page, calls, replies


def test_web_record_consent_requires_choice_and_confirmed_withdrawal(web_record_consent):
    from playwright.sync_api import expect

    page, calls, replies = web_record_consent
    off = dict(json={"agreed": False, "decided_at": None})
    on = dict(json={"agreed": True, "decided_at": "2026-12-28T01:00:00Z"})
    replies.extend(
        [off, off, on, dict(json={"agreed": False, "decided_at": "2026-12-29T01:00:00Z"})]
    )
    opener = page.get_by_role("button", name="개선용 사용 기록")
    opener.click()
    panel = page.get_by_role("dialog", name="개선용 사용 기록")
    expect(panel).to_contain_text("미선택")
    for text in ("웹 Playground", "Mock", "앱·API", "운영자", "민감정보", "30일", "불이익 없이"):
        expect(panel).to_contain_text(text)
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    panel.get_by_role("button", name="선택하지 않고 닫기").click()
    expect(panel).to_be_hidden()
    assert calls == [("GET", None)]

    page.locator("#settings").click()
    opener.click()
    panel.get_by_role("button", name="동의하기").click()
    expect(panel).to_contain_text("동의함")
    withdraw = panel.get_by_role("button", name="동의 철회")
    confirmations = []

    def confirm(dialog):
        confirmations.append(dialog.message)
        if len(confirmations) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", confirm)
    withdraw.click()
    assert "즉시 삭제" in confirmations[0] and "되돌릴 수 없습니다" in confirmations[0]
    assert calls == [("GET", None), ("GET", None), ("PUT", {"agreed": True})]
    withdraw.click()
    expect(panel).to_contain_text("삭제했습니다")
    expect(withdraw).to_have_count(0)
    assert calls[3:] == [("PUT", {"agreed": False})]


def test_web_record_consent_rechecks_uncertain_save_without_resubmitting(web_record_consent):
    from playwright.sync_api import expect

    page, calls, replies = web_record_consent
    replies.extend(
        [
            dict(status=404, json={"detail": "unavailable"}),
            dict(json={"agreed": False, "decided_at": None}),
            dict(status=503, json={"detail": "private-error"}),
            dict(json={"agreed": True, "decided_at": "2026-12-28T01:00:00Z"}),
        ]
    )
    page.get_by_role("button", name="개선용 사용 기록").click()
    panel = page.get_by_role("dialog")
    expect(panel).to_contain_text("지원하지 않습니다")
    expect(panel.get_by_role("button", name="동의하기")).to_have_count(0)
    retry = panel.get_by_role("button", name="다시 조회")
    retry.click()
    panel.get_by_role("button", name="동의하기").click()
    expect(panel).to_contain_text("저장 결과를 확인하지 못했습니다")
    expect(panel).not_to_contain_text("private-error")
    retry.click()
    expect(panel).to_contain_text("동의함")
    assert calls == [("GET", None), ("GET", None), ("PUT", {"agreed": True}), ("GET", None)]


def test_new_gmail_is_listed_as_plain_text(playground):
    from playwright.sync_api import expect

    page, _, errors = playground
    config = dict(
        default_mode="mock",
        shared=True,
        web_session=True,
        tools=[],
        system_prompt="테스트",
        max_model_calls=2,
        max_tool_calls=1,
    )
    mail = dict(
        subject="<img src=x> 회의 시간 변경",
        sender="friend@example.com",
        received_at="2026-12-30T05:30:00Z",
        judgment=dict(
            status="notify",
            message="<img src=y> 일정을 확인하세요.",
            steps=[
                dict(
                    stage="model_input", total=1, added=[dict(type="tool", text="<img src=z> 본문")]
                ),
                dict(stage="model_choice", calls=[dict(tool="get_schedule", args={"day": "내일"})]),
                dict(
                    stage="tool",
                    name="get_schedule",
                    event="tool_completed",
                    outcome="succeeded",
                    ms=12,
                ),
                dict(stage="result", run_id="r1", message="일정을 확인하세요."),
            ],
        ),
    )
    replies = [
        dict(json=dict(status="watching", mails=[mail])),
        dict(json=dict(status="not_connected", mails=[])),
        dict(status=503, json={"detail": "조회 실패"}),
    ]
    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/runs/gmail", lambda route: route.fulfill(**replies.pop(0)))
    page.goto("https://playground.example.invalid/")
    page.locator("#connection.ready").wait_for()
    page.locator("#settings").click()
    page.get_by_role("button", name="Gmail 새 메일").click()
    panel = page.locator(".usage-report")
    expect(panel).to_contain_text("새 메일을 기다리는 중")
    expect(panel.locator(".usage-item")).to_contain_text("<img src=x> 회의 시간 변경")
    expect(panel.locator(".usage-item")).to_contain_text("friend@example.com")
    expect(panel).to_contain_text("알림 필요")
    expect(panel).to_contain_text("<img src=y> 일정을 확인하세요.")
    steps = panel.locator("details ol")
    expect(steps).to_be_hidden()
    panel.get_by_text("판단 과정 (4단계)").click()
    expect(steps).to_be_visible()
    expect(steps).to_contain_text("<img src=z> 본문")
    expect(steps).to_contain_text('get_schedule {"day":"내일"}')
    expect(steps).to_contain_text("succeeded · 12ms")
    expect(steps).to_contain_text("실행 ID: r1")
    expect(panel.locator("img")).to_have_count(0)
    assert panel.evaluate("element => element.scrollWidth <= element.clientWidth")
    refresh = panel.get_by_role("button", name="새로 고침")
    refresh.click()
    expect(panel).to_contain_text("연결한 Gmail이 없습니다")
    expect(panel.locator(".usage-item")).to_have_count(0)
    refresh.click()
    expect(panel).to_contain_text("조회 실패")
    assert errors == []


def test_playground_loop_picker_is_explicit_and_restores_the_same_run(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    sent = []

    def accept(route):
        sent.append((urlsplit(route.request.url).path, route.request.post_data_json))
        route.fulfill(status=202, json=view)

    page.route("**/runs/read", accept)
    page.route("**/runs", accept)
    expect(page).to_have_title("Iris Agent Playground")
    expect(page.locator(".brand")).to_have_text("Iris")
    expect(page.locator("#defaultLoop")).to_be_checked()
    start(page, "월요일 일정")
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "기존 답변"})
    assert sent[0][0] == "/runs"
    page.locator("#readLoop").check()
    expect(page.locator("#hint")).to_contain_text("가상 조회")
    expect(page.locator("#mode")).to_have_value("mock")
    page.locator("#mode").select_option("openai")
    expect(page.locator("#hint")).to_contain_text("OpenAI에 전송하며 요금이 발생합니다")
    expect(page.locator("#hint")).to_contain_text("개인 정보와 비공개 링크")
    page.locator("#mode").select_option("bedrock")
    expect(page.locator("#hint")).to_contain_text("BEDROCK_PROJECT_ID")
    page.locator("#mode").select_option("mock")
    view.update(run_id="95e64916-558d-4857-8e85-8d859767a6d2", agent_loop="7c", mode="mock")
    page.route("**/runs/" + view["run_id"], lambda route: route.fulfill(json=view))
    start(page, "월요일 일정")
    assert sent[1][0] == "/runs/read" and "previous_run_id" not in sent[1][1]
    assert sent[0][1]["request_id"] != sent[1][1]["request_id"]
    expect(page.locator("#defaultLoop")).to_be_disabled()
    reload_playground(page)
    expect(page.locator("#readLoop")).to_be_checked()
    expect(page.locator("#readLoop")).to_be_disabled()
    assert len(sent) == 2
    emit(page, "result", {**view, "status": "completed", "message": "가상 조회 답변"})
    page.locator("#defaultLoop").check()
    start(page, "월요일 일정")
    assert sent[2][0] == "/runs" and "previous_run_id" not in sent[2][1]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_gateway_only_changes_explicit_openai_starts(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    mode = page.locator("#mode")
    gateway = page.get_by_role("combobox", name="LLM Gateway")
    expect(gateway).to_be_disabled()
    expect(gateway.locator("option:checked")).to_have_text("OpenAI 전용")
    mode.select_option("openai")
    expect(gateway).to_have_value("")
    expect(gateway.locator("option:checked")).to_have_text("서버 기본")
    expect(page.locator("#modeNote")).to_have_text("Luna · Terra 자동 선택")
    with page.expect_request("**/runs") as default:
        start(page, "일정 조회")
    assert set(default.value.post_data_json) == {"message", "mode", "request_id"}
    emit(page, "result", {"run_id": "r1", "status": "completed", "message": "조회 완료"})

    gateway.select_option("terra")
    expect(page.locator("#modeNote")).to_contain_text("Terra 고정")
    expect(page.locator("#hint")).to_contain_text("요금이 발생합니다")
    view.update(run_id="r2", mode="openai", llm_gateway="terra")
    page.route("**/runs/gateway", lambda route: route.fulfill(json=view))
    with page.expect_request("**/runs/gateway") as override:
        start(page, "다시 조회")
    body = override.value.post_data_json
    assert UUID(body.pop("request_id")).version == 4
    assert body == {
        "message": "다시 조회",
        "mode": "openai",
        "llm_gateway": "terra",
        "previous_run_id": "r1",
    }
    expect(gateway).to_be_disabled()
    assert page.evaluate("subscriptions.at(-1)") == "/runs/r2/events"
    # 선택한 모델로 실제 호출 내역을 추측하지 않는다.
    summary = {"model_calls": 0, "tool_calls": 0, "duration_ms": 20}
    emit(page, "result", {**view, "status": "completed", "message": "완료", "summary": summary})
    expect(page.locator(".answer-model")).to_have_text("모델 호출 없음")
    expect(page.locator(".answer-cost")).to_have_text("예상 비용 $0.00")
    expect(gateway).to_be_enabled()

    mode.select_option("bedrock")
    expect(gateway).to_be_disabled()
    expect(gateway).to_have_value("")
    mode.select_option("mock")
    view.pop("llm_gateway")
    view.update(run_id="r3", mode="mock")
    with page.expect_request("**/runs") as offline:
        start(page, "가상 조회")
    assert "llm_gateway" not in offline.value.post_data_json
    emit(page, "result", {**view, "status": "completed", "message": "완료"})
    mode.select_option("openai")
    expect(gateway).to_have_value("")
    gateway.select_option("luna")
    page.route("**/config", lambda route: route.fulfill(json={"openai_model": None}))
    page.evaluate("dispatchEvent(new Event('iris:config'))")
    expect(gateway).to_be_disabled()
    expect(gateway.locator("option:checked")).to_have_text("OpenAI 설정 필요")


def test_hybrid_gateway_requires_openai_and_read_loop(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    mode = page.locator("#mode")
    gateway = page.locator("#llmGateway")
    hybrid = gateway.locator('option[value="hybrid"]')
    hint = page.locator("#hint")
    mode.select_option("openai")
    expect(hybrid).to_be_disabled()
    gateway.select_option("luna")
    page.locator("#readLoop").check()
    expect(gateway).to_have_value("luna")
    expect(hybrid).to_be_enabled()
    gateway.select_option("hybrid")
    mode.select_option("bedrock")
    expect(hybrid).to_be_disabled()
    expect(gateway).to_have_value("")
    mode.select_option("openai")
    expect(gateway).to_have_value("")
    gateway.select_option("hybrid")
    expect(page.locator("#modeNote")).to_contain_text("혼합 · 7c")
    expect(hint).to_contain_text("첫 계획은 Luna")
    expect(hint).to_contain_text("심층 계획이 필요하다고 판단할 때만 Terra를 최대 한 번")
    expect(hint).to_contain_text("OpenAI에 전송하며 요금이 발생합니다")
    view.update(mode="openai", llm_gateway="hybrid", agent_loop="7c")
    page.route("**/runs/gateway", lambda route: route.fulfill(json=view))
    with page.expect_request("**/runs/gateway") as request:
        start(page, "월요일 일정")
    body = request.value.post_data_json
    assert body["llm_gateway"] == "hybrid" and body["agent_loop"] == "7c"
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    emit(page, "result", {**view, "status": "completed", "message": "가상 조회 완료"})

    page.locator("#defaultLoop").check()
    expect(hybrid).to_be_disabled()
    expect(gateway).to_have_value("")
    expect(hint).not_to_contain_text("심층 계획")
    view.clear()
    view.update(run_id="r2", status="running", mode="openai")
    with page.expect_request("**/runs") as default:
        start(page, "다시 조회")
    assert set(default.value.post_data_json) == {"message", "mode", "request_id"}


@pytest.mark.parametrize(
    ("selection", "hint", "queued"),
    [
        ("auto", "역할에 따라", False),
        ("hybrid", "첫 계획은 Luna", False),
        ("hybrid", "첫 계획은 Luna", True),
    ],
)
def test_gateway_read_loop_restores_websocket_without_resubmitting(
    websocket, selection, hint, queued
):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    enable_queue(page)
    page.goto(page.url + "admin/")
    page.locator("#connection.ready").wait_for()
    view.update(mode="openai", llm_gateway=selection, agent_loop="7c")
    path = "/admin/runs/queue" if queued else "/admin/runs/gateway"
    if queued:
        page.locator("#queueRuntime").check()
        view["runtime"] = "7a"
    page.route("**" + path, lambda route: route.fulfill(json=view))
    page.locator("#mode").select_option("openai")
    page.locator("#readLoop").check()
    gateway = page.locator("#llmGateway")
    gateway.select_option(selection)
    expect(page.locator("#hint")).to_contain_text(hint)
    expect(page.locator("#hint")).to_contain_text("가상 조회")
    with page.expect_request("**" + path) as request:
        start_socket(page)
    body = request.value.post_data_json
    assert UUID(body.pop("request_id")).version == 4
    if queued:
        assert body.pop("runtime") == "7a"
    assert body == {
        "message": "일정 알려줘",
        "mode": "openai",
        "llm_gateway": selection,
        "agent_loop": "7c",
    }
    apply_frame(page, socket_hello(page, "/admin"), view)
    reload_playground(page)
    subscription = socket_hello(page, "/admin")
    expect(gateway).to_have_value(selection)
    expect(page.locator("#hint")).to_contain_text(hint)
    expect(gateway).to_be_disabled()
    expect(page.locator("#readLoop")).to_be_checked()
    expect(page.locator("#wsTransport")).to_be_checked()
    expect(page.locator("#queueRuntime" if queued else "#defaultRuntime")).to_be_checked()
    expect(page.locator("#queueRuntime")).to_be_disabled()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view.update(status="completed", message="가상 조회 완료")
    apply_frame(page, subscription, view)
    expect(gateway).to_be_enabled()
    expect(page.locator(".answer")).to_have_text("가상 조회 완료")
    assert [url for method, url in requests if method == "POST"] == [path]


@pytest.mark.parametrize(("first", "changed"), [("luna", "terra"), ("hybrid", "auto")])
def test_gateway_retries_keep_id_only_for_same_selection(playground, first, changed):
    from playwright.sync_api import expect

    page, _, _ = playground
    page.evaluate("() => { Object.defineProperty(crypto, 'randomUUID', {value:undefined}); }")
    page.locator("#mode").select_option("openai")
    if first == "hybrid":
        page.locator("#readLoop").check()
    posts = []

    def fail(route):
        posts.append(route.request.post_data_json)
        if len(posts) < 3:
            route.abort()
        else:
            route.fulfill(status=422, json={"detail": "서버의 역할별 설정과 충돌합니다."})

    page.route("**/runs/gateway", fail)
    for index, selection in enumerate([first, first, changed]):
        page.locator("#llmGateway").select_option(selection)
        page.locator("#question").fill("같은 질문")
        page.locator("#send").click()
        message = "접수 여부" if index < 2 else "서버의 역할별 설정과 충돌합니다."
        expect(page.locator(".answer").nth(index)).to_contain_text(message)
    assert posts[0] == posts[1] and posts[0]["llm_gateway"] == first
    assert posts[2]["llm_gateway"] == changed
    assert UUID(posts[0]["request_id"]).version == UUID(posts[2]["request_id"]).version == 4
    assert posts[0]["request_id"] != posts[2]["request_id"]


def test_tools_loop_requires_current_web_capability_and_configured_model(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    tools = page.get_by_role("radio", name="7c · 실제 조회")
    mode = page.locator("#mode")
    mode.select_option("openai")
    expect(tools).to_be_disabled()  # 이전 서버에는 read_tools가 없다.
    config = {
        "default_mode": "mock",
        "openai_model": "gpt-6-luna",
        "read_tools": {"browser": True, "calendar": True},
        "phone_enabled": True,
    }
    page.route("**/config", lambda route: route.fulfill(json=config))
    reload_playground(page)
    expect(tools).to_be_disabled()
    mode.select_option("bedrock")
    expect(tools).to_be_disabled()
    mode.select_option("openai")
    tools.check()
    expect(mode.locator("option[value=mock]")).to_be_disabled()
    expect(mode.locator("option[value=bedrock]")).to_be_disabled()
    expect(page.locator("#phone")).to_be_hidden()
    expect(page.locator(".prompts button:visible")).to_have_count(2)
    page.locator("#question").fill("내일 내 일정 알려줘")
    expect(page.locator("#send")).to_be_enabled()

    config["read_tools"] = {"browser": False, "calendar": False}
    page.evaluate("dispatchEvent(new Event('iris:config'))")
    expect(tools).to_be_disabled()
    expect(tools).to_be_checked()
    expect(page.locator("#send")).to_be_disabled()
    expect(page.locator(".prompts button:visible")).to_have_count(0)
    page.locator("#question").press("Enter")
    expect(page.locator(".answer")).to_have_count(0)
    page.locator("#defaultLoop").check()
    expect(page.locator("#phone")).to_be_visible()
    expect(mode.locator("option[value=mock]")).to_be_enabled()
    expect(page.locator(".prompts button:visible")).to_have_count(4)


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize(
    ("mode", "tool", "example", "notice"),
    [
        ("openai", "browser", "https://example.com/ 문서 제목 알려줘", "AWS Bedrock 또는 OpenAI"),
        ("bedrock", "calendar", "내일 내 일정 알려줘", "내 일정 결과는 모델에 보내지 않습니다"),
    ],
)
def test_tools_loop_sends_only_available_example_and_restores_sse(
    playground, mode, tool, example, notice, queued
):
    from playwright.sync_api import expect

    page, view, _ = playground
    config = {"default_mode": mode, f"{mode}_model": "test", "read_tools": {tool: True}}
    posts = []

    def accept(route):
        posts.append(route.request.post_data_json)
        route.fulfill(status=202, json=view)

    if queued:
        config["runtime_7a"] = True
        view["runtime"] = "7a"
    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/runs/queue" if queued else "**/runs/tools", accept)
    view.update(mode=mode, agent_loop="7c-tools")
    reload_playground(page)
    if queued:
        page.locator("#queueRuntime").check()
    tools = page.locator("#toolsLoop")
    tools.check()
    hint = page.locator("#hint")
    expect(hint).to_contain_text("로그인, 변경, 파일, 이전 대화 미지원")
    expect(hint).to_contain_text("요금이 발생합니다")
    expect(hint).to_contain_text(notice)
    if mode == "bedrock":
        expect(page.locator("#llmGateway")).to_be_disabled()
    prompt = page.locator(".prompts button:visible")
    expect(prompt).to_have_text([example])
    page.evaluate("() => { Object.defineProperty(crypto, 'randomUUID', {value:undefined}); }")
    prompt.click()
    page.wait_for_function("() => !!window.stream")
    [body] = posts
    assert UUID(body.pop("request_id")).version == 4
    if queued:
        assert body.pop("runtime") == "7a"
    assert body == {"message": example, "mode": mode, "agent_loop": "7c-tools"}
    expect(page.locator("#readLoop")).to_be_disabled()
    reload_playground(page)
    expect(tools).to_be_checked()
    expect(tools).to_be_disabled()
    expect(page.locator("#queueRuntime" if queued else "#defaultRuntime")).to_be_checked()
    expect(page.locator("#mode")).to_have_value(mode)
    assert len(posts) == 1 and page.evaluate("subscriptions") == ["/runs/r1/events"]
    emit(page, "result", {**view, "status": "completed", "message": "조회 완료"})
    expect(page.locator(".answer.tools-loop")).to_have_text("조회 완료")
    page.locator("#defaultLoop").check()
    page.locator("#defaultRuntime").check()
    with page.expect_request("**/runs") as new_run:
        start(page, example)
    assert set(new_run.value.post_data_json) == {"message", "mode", "request_id"}


@pytest.mark.parametrize("queued", [False, True])
def test_tools_loop_gateway_retries_and_restores_websocket(websocket, queued):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    config = {"default_mode": "openai", "openai_model": "test", "read_tools": {"calendar": True}}
    posts = []

    def accept(route):
        posts.append(route.request.post_data_json)
        if len(posts) < 3:
            route.abort()
        else:
            route.fulfill(status=202, json=view)

    if queued:
        config["runtime_7a"] = True
        view["runtime"] = "7a"
        page.route("**/runs/queue", accept)
    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/runs/tools", accept)
    page.route("**/runs/gateway", accept)
    view.update(mode="openai", llm_gateway="hybrid", agent_loop="7c-tools")
    page.goto(page.url + "admin/")
    page.locator("#connection.ready").wait_for()
    if queued:
        page.locator("#queueRuntime").check()
    page.locator("#wsTransport").check()
    gateway = page.locator("#llmGateway")
    for index, loop in enumerate(["#readLoop", "#toolsLoop", "#toolsLoop"]):
        page.locator(loop).check()
        gateway.select_option("hybrid")
        page.locator("#question").fill("내일 내 일정 알려줘")
        page.locator("#send").click()
        if index < 2:
            expect(page.locator(".answer").nth(index)).to_contain_text("접수 여부")
    apply_frame(page, socket_hello(page, "/admin"), view)
    assert posts[0]["agent_loop"] == "7c"
    assert posts[0]["request_id"] != posts[1]["request_id"]
    assert posts[1] == posts[2] and UUID(posts[2]["request_id"]).version == 4
    assert posts[2]["agent_loop"] == "7c-tools" and posts[2]["llm_gateway"] == "hybrid"
    if queued:
        assert all(body["runtime"] == "7a" for body in posts)
    reload_playground(page)
    subscription = socket_hello(page, "/admin")
    expect(page.locator("#toolsLoop")).to_be_checked()
    expect(page.locator("#queueRuntime" if queued else "#defaultRuntime")).to_be_checked()
    expect(page.locator("#wsTransport")).to_be_checked()
    expect(gateway).to_have_value("hybrid")
    expect(gateway).to_be_disabled()
    expect(page.locator("#hint")).not_to_contain_text("가상")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    view.update(status="completed", message="조회 완료")
    apply_frame(page, subscription, view)
    expect(page.locator(".answer")).to_have_text("조회 완료")
    expect(gateway).to_be_enabled()
    expected = ["queue"] * 3 if queued else ["gateway", "tools", "tools"]
    assert [url for method, url in requests if method == "POST"] == [
        "/admin/runs/" + path for path in expected
    ]


def test_queue_requires_server_support_and_never_falls_back_silently(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    queue = page.get_by_role("radiogroup", name="Runtime").get_by_role(
        "radio", name="7a · 큐 + Worker"
    )
    expect(page.locator("#defaultRuntime")).to_be_checked()
    expect(queue).to_be_disabled()
    enable_queue(page)
    reload_playground(page)
    queue.check()
    page.route("**/config", lambda route: route.fulfill(json={"runtime_7a": False}))
    page.evaluate("dispatchEvent(new Event('iris:config'))")
    expect(queue).to_be_disabled()
    expect(queue).to_be_checked()
    page.locator("#question").fill("월요일 일정")
    page.locator("#send").click()
    expect(page.locator("#hint")).to_contain_text("7a를 사용할 수 없습니다")
    assert page.evaluate("subscriptions") == []
    page.locator("#defaultRuntime").check()
    with page.expect_request("**/runs") as request:
        start(page, "월요일 일정")
    assert set(request.value.post_data_json) == {"message", "mode", "request_id"}


def test_browser_session_is_opt_in_and_restores_without_resubmitting(playground):
    from playwright.sync_api import expect

    page, view, _ = playground
    enable_queue(page, browser_sessions=True, read_tools={"browser": True})
    reload_playground(page)
    picker = page.locator("#browserRoute")
    expect(picker).to_be_hidden()
    page.locator("#queueRuntime").check()
    expect(picker).to_be_disabled()
    page.locator("#mode").select_option("openai")
    expect(picker).to_have_value("")
    picker.select_option("14-8-1")
    page.locator("#readLoop").check()
    expect(picker).to_be_disabled()
    expect(picker).to_have_value("")
    page.locator("#toolsLoop").check()
    picker.select_option("14-8-1")
    view.update(runtime="7a", mode="openai", agent_loop="7c-tools", browser_route="14-8-1")
    posts = []

    def submit(route):
        posts.append(route.request.post_data_json)
        route.fulfill(json=view)

    page.route("**/runs/queue", submit)
    start(page, "https://example.com/ 문서 제목 알려줘")
    expect(picker).to_be_disabled()
    reload_playground(page)
    expect(picker).to_have_value("14-8-1")
    expect(picker).to_be_disabled()
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    assert len(posts) == 1 and posts[0]["browser_route"] == "14-8-1"
    assert posts[0]["runtime"] == "7a" and posts[0]["agent_loop"] == "7c-tools"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_browser_retry_does_not_switch_routes_on_config_refresh(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    enable_queue(page, browser_sessions=True)
    reload_playground(page)
    page.locator("#queueRuntime").check()
    page.locator("#mode").select_option("openai")
    picker = page.locator("#browserRoute")
    picker.select_option("14-8-1")
    posts = []

    def fail(route):
        posts.append(route.request.post_data_json)
        route.abort()

    page.route("**/runs/queue", fail)
    page.locator("#question").fill("문서 제목")
    page.locator("#send").click()
    expect(page.locator(".answer")).to_contain_text("접수 여부")
    enable_queue(page, browser_sessions=False)
    page.evaluate("dispatchEvent(new Event('iris:config'))")
    expect(picker).to_be_disabled()
    expect(picker).to_have_value("14-8-1")
    page.locator("#question").fill("문서 제목")
    page.locator("#send").click()
    expect(page.locator("#hint")).to_contain_text("공개 브라우저 설정 필요")
    assert len(posts) == 1
    enable_queue(page, browser_sessions=True)
    page.evaluate("dispatchEvent(new Event('iris:config'))")
    expect(picker).to_be_enabled()
    page.locator("#send").click()
    expect(page.locator(".answer").nth(1)).to_contain_text("접수 여부")
    assert len(posts) == 2 and posts[0] == posts[1]


def test_queue_preserves_conversation_and_resumes_question_over_sse(playground):
    from playwright.sync_api import expect

    page, view, answers = playground
    enable_queue(page)
    reload_playground(page)
    queue = page.locator("#queueRuntime")
    default = page.locator("#defaultRuntime")
    expect(queue).to_be_enabled()
    expect(default).to_be_checked()
    page.locator("#mode").select_option("bedrock")
    view.update(run_id="r0", mode="bedrock")
    with page.expect_request("**/runs") as first:
        start(page, "일정 조회")
    assert set(first.value.post_data_json) == {"message", "mode", "request_id"}
    emit(page, "result", {**view, "status": "completed", "message": "조회 완료"})

    page.evaluate("() => { Object.defineProperty(crypto, 'randomUUID', {value:undefined}); }")
    queue.check()
    view.update(run_id="r1", runtime="7a")
    page.route("**/runs/queue", lambda route: route.fulfill(json=view))
    with page.expect_request("**/runs/queue") as queued:
        start(page, "다음 일정")
    body = queued.value.post_data_json
    assert UUID(body.pop("request_id")).version == 4
    assert body == {
        "message": "다음 일정",
        "mode": "bedrock",
        "runtime": "7a",
        "previous_run_id": "r0",
    }
    expect(default).to_be_disabled()
    expect(queue).to_be_disabled()
    view.update(
        status="waiting_clarification",
        clarification={
            "question_id": "q1",
            "expires_at": "2030-04-08T12:00:00Z",
            "preview": {"title": "어느 요일인가요?", "kind": "text", "submit_label": "답변"},
        },
    )
    emit(page, "clarification", {"run_id": "r1", "question_id": "q1"})
    card = page.locator(".clarification-preview")
    expect(card).to_have_count(1)
    reload_playground(page)
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    expect(queue).to_be_checked()
    expect(default).to_be_disabled()
    expect(page.locator("#mode")).to_have_value("bedrock")
    card.get_by_label("추가 질문 답변").fill("월요일")
    card.get_by_role("button", name="답변").click()
    expect(card).to_have_count(0)
    assert answers == [{"question_id": "q1", "text": "월요일"}]
    emit(page, "result", {**view, "status": "completed", "message": "월요일 회의"})
    expect(page.locator(".answer")).to_have_text("월요일 회의")
    default.check()
    view.pop("runtime")
    view.update(run_id="r2")
    with page.expect_request("**/runs") as legacy:
        start(page, "회의 시간")
    body = legacy.value.post_data_json
    assert "runtime" not in body and body["previous_run_id"] == "r1"


def test_queue_retries_reuse_id_only_for_the_same_runtime(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    enable_queue(page)
    reload_playground(page)
    page.locator("#readLoop").check()
    posts = []

    def fail(route):
        posts.append((urlsplit(route.request.url).path, route.request.post_data_json))
        route.abort()

    page.route("**/runs/queue", fail)
    page.route("**/runs/read", fail)
    for index, runtime in enumerate(["#queueRuntime", "#queueRuntime", "#defaultRuntime"]):
        page.locator(runtime).check()
        page.locator("#question").fill("같은 질문")
        page.locator("#send").click()
        expect(page.locator(".answer").nth(index)).to_contain_text("접수 여부")
    assert posts[0] == posts[1]
    (path, body), _, (legacy, default) = posts
    assert path == "/runs/queue"
    assert body["request_id"] != default["request_id"]
    assert UUID(body.pop("request_id")).version == UUID(default.pop("request_id")).version == 4
    assert body == {"message": "같은 질문", "mode": "mock", "runtime": "7a", "agent_loop": "7c"}
    assert legacy == "/runs/read" and default == {"message": "같은 질문", "mode": "mock"}


@pytest.mark.parametrize(
    "first", ["submitted", "full", "accepted", "unknown_outcome", "offline", "wrong_run", "503"]
)
def test_queue_read_receipt_recovers_without_another_submission(websocket, first):
    from playwright.sync_api import expect

    page, view, _, _, requests = websocket
    enable_queue(page, runtime_read_receipts=True)
    reload_playground(page)
    page.locator("#queueRuntime").check()
    page.locator("#readLoop").check()
    view.update(runtime="7a", agent_loop="7c", mode="mock")
    body = {"message": "월요일 일정", "mode": "mock", "runtime": "7a", "agent_loop": "7c"}
    key = {"request_id": "7a145116-558d-8857-8e85-8d859767a6d2"}
    posts = []

    def receive(route):
        path = urlsplit(route.request.url).path
        if route.request.method == "POST":
            posts.append(route.request.post_data_json)
        if path == "/runs/queue/prepare":
            route.fulfill(json=key)
        elif path == "/runs/queue/submit":
            if first == "full" and len(posts) == 2:
                route.fulfill(status=429, json={"detail": "7a 큐가 가득 찼습니다."})
            elif first == "503":
                route.fulfill(status=503, json={"detail": "접수 미확인"})
            elif first in {"full", "submitted"}:
                route.fulfill(status=202, json=view)
            else:
                route.abort()
        elif path == "/runs/status":
            if len(posts) == 3 and first == "offline":
                route.abort()
            elif len(posts) == 3 and first == "unknown_outcome":
                route.fulfill(json={"state": first})
            else:
                route.fulfill(json={"state": "accepted", "run_id": "r1"})
        elif path == "/runs/r1":
            wrong = len(posts) == 3 and first == "wrong_run"
            route.fulfill(json={**view, "run_id": "r2" if wrong else "r1"})
        else:
            route.abort()

    page.route("**/runs/**", receive)
    expected = [("POST", "/runs/queue/prepare"), ("POST", "/runs/queue/submit")]
    lookup = ("POST", "/runs/status")
    original = ("GET", "/runs/r1")
    if first == "full":
        page.locator("#question").fill(body["message"])
        page.locator("#send").click()
        expect(page.locator(".answer")).to_contain_text("7a 큐가 가득 찼습니다.")
        assert requests == expected
        expected.append(("POST", "/runs/queue/submit"))
    elif first not in {"submitted", "accepted", "503"}:
        page.locator("#question").fill(body["message"])
        page.locator("#send").click()
        warning = "실행 상태" if first == "wrong_run" else "접수 여부"
        expect(page.locator(".answer")).to_contain_text(warning + "를 확인하지 못했습니다")
        expect(page.locator(".answer")).to_contain_text("상태만 조회")
        expect(page.locator("#status")).to_have_text("미확인")
        expected.append(lookup)
        if first == "wrong_run":
            expected.append(original)
        assert requests == expected
        assert page.evaluate("({...sessionStorage, ...localStorage})") == {}
        assert page.evaluate("subscriptions") == []

    start(page, body["message"])
    if first not in {"submitted", "full"}:
        expected.extend([lookup, original])
    assert requests == expected
    assert posts == [body] + [body | key] * (2 if first == "full" else 1) + [key] * expected.count(
        lookup
    )
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]
    assert page.evaluate("({...sessionStorage, ...localStorage})") == {"hearts-run": "r1"}


def test_queue_read_receipts_only_apply_to_mock_7a_7c(playground):
    page, view, _ = playground
    enable_queue(page, runtime_read_receipts=True)
    reload_playground(page)
    page.route("**/runs/queue", lambda route: route.fulfill(json=view))
    page.route("**/runs/read", lambda route: route.fulfill(json=view))
    for runtime, loop, mode, path in [
        ("queueRuntime", "defaultLoop", "mock", "queue"),
        ("queueRuntime", "readLoop", "openai", "queue"),
        ("defaultRuntime", "readLoop", "mock", "read"),
    ]:
        page.locator("#" + runtime).check()
        page.locator("#" + loop).check()
        page.locator("#mode").select_option(mode)
        with page.expect_request("**/runs/" + path) as request:
            start(page, "월요일 일정")
        assert UUID(request.value.post_data_json["request_id"]).version == 4
        emit(page, "result", {**view, "status": "completed", "message": "조회 완료"})


def test_tools_retry_separates_runtime_and_provider_without_gateway(playground):
    from playwright.sync_api import expect

    page, _, _ = playground
    config = {
        "default_mode": "openai",
        "openai_model": "test",
        "bedrock_model": "test",
        "read_tools": {"calendar": True},
        "runtime_7a": True,
    }
    posts = []

    def fail(route):
        posts.append((urlsplit(route.request.url).path, route.request.post_data_json))
        route.abort()

    page.route("**/config", lambda route: route.fulfill(json=config))
    page.route("**/runs/queue", fail)
    page.route("**/runs/tools", fail)
    reload_playground(page)
    page.locator("#toolsLoop").check()
    for index, mode in enumerate(["openai", "openai", "bedrock", "bedrock"]):
        if index == 1:
            page.locator("#queueRuntime").check()
        page.locator("#mode").select_option(mode)
        page.locator("#question").fill("내일 내 일정 알려줘")
        page.locator("#send").click()
        expect(page.locator(".answer").nth(index)).to_contain_text("접수 여부")
    assert [path for path, _ in posts] == ["/runs/tools"] + ["/runs/queue"] * 3
    assert len({body["request_id"] for _, body in posts[:3]}) == 3
    assert posts[2] == posts[3]
    assert all(body["agent_loop"] == "7c-tools" and "llm_gateway" not in body for _, body in posts)


@pytest.mark.parametrize("selection", ["14-8-2", "14-8-2-kat"])
def test_phone_uses_only_the_selected_web_route_after_reload(playground, selection):
    from playwright.sync_api import expect

    page, _, _ = playground
    real = selection == "14-8-2-kat"
    enable_queue(page, mock_phone=True, phone_enabled=real, kat_phone=real)
    reload_playground(page)
    picker = page.locator("#phoneRoute")
    expect(picker).to_be_hidden()
    page.locator("#queueRuntime").check()
    expect(picker).to_have_value("")
    if not real:
        expect(page.locator("#phone")).to_be_hidden()
        expect(picker.locator("option").nth(2)).to_be_disabled()
    picker.select_option(selection)
    expect(page.locator("#defaultRuntime")).to_be_disabled()
    expect(page.locator("#readLoop")).to_be_disabled()
    view = {
        "id": "c1",
        "approval": "pending",
        "status": "PENDING",
        "finished": False,
        "details": {"objective": "가상 문의"},
        "destination": "01000000000",
        "phone_route": selection,
        "reporting": True,
        "expires_at": page.evaluate("new Date(Date.now() + 300000).toISOString()"),
    }
    posts = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if route.request.method == "POST":
            posts.append(path)
            if path.endswith("/decision"):
                view.update(approval="consumed", status="IN_PROGRESS")
            if path.endswith("/end"):
                view.update(finished=True, status="CANCELED")
        route.fulfill(json=view)

    page.route("**/runs/queue/phone**", respond)
    page.route("**/phone-calls**", respond)
    page.locator("#question").fill("가상 문의")
    page.get_by_role("button", name="실제 KAT 전화 준비" if real else "모의 전화 준비").click()
    if real:
        number = page.locator(".phone-form input[type=tel]")
        expect(number).to_have_value("")
        number.fill(view["destination"])
    page.get_by_role("button", name="초안 만들기").click()
    card = page.locator(".phone-card")
    if real:
        expect(card).to_contain_text("실제 전화")
        expect(card).to_contain_text("요금")
    else:
        expect(card).not_to_contain_text("KAT")
    page.get_by_role("button", name="전화 걸기" if real else "모의 통화 시작").click()
    expect(card).to_contain_text("통화 중")
    reload_playground(page)
    expect(picker).to_have_value(selection)
    page.get_by_role("button", name="전화 끊기" if real else "모의 통화 끊기").click()
    expect(card).to_contain_text("발신 취소됨" if real else "모의 통화를 중단했습니다")
    base = "/runs/queue/phone-kat" if real else "/runs/queue/phone"
    assert posts == [base, base + "/c1/decision", base + "/c1/end"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("selection", ["14-8-2", "14-8-2-kat"])
def test_phone_chat_preserves_the_route_and_never_falls_back(playground, selection):
    from playwright.sync_api import expect

    page, view, _ = playground
    enable_queue(page, mock_phone=True, phone_enabled=True, kat_phone=True)
    reload_playground(page)
    page.locator("#queueRuntime").check()
    picker = page.locator("#phoneRoute")
    picker.select_option(selection)
    page.locator("#question").fill("가상 문의")
    page.locator("#send").click()
    expect(page.locator("#hint")).to_contain_text("OpenAI")
    assert page.evaluate("subscriptions") == []
    page.locator("#mode").select_option("openai")
    view.update(runtime="7a", mode="openai", phone_route=selection)
    posts = []

    def submit(route):
        posts.append(route.request.post_data_json)
        route.fulfill(json=view)

    page.route("**/runs/queue", submit)
    start(page, "가상 문의")
    expect(picker).to_be_disabled()
    reload_playground(page)
    expect(picker).to_have_value(selection)
    assert len(posts) == 1 and posts[0]["phone_route"] == selection
    assert page.evaluate("subscriptions") == ["/runs/r1/events"]


def test_delayed_kat_call_follows_the_original_operation_after_approval(playground):
    from playwright.sync_api import expect

    page, view, decisions = playground
    selection = "14-8-2-kat"
    enable_queue(page, mock_phone=True, phone_enabled=True, kat_phone=True)
    reload_playground(page)
    page.locator("#queueRuntime").check()
    page.locator("#phoneRoute").select_option(selection)
    page.locator("#mode").select_option("openai")
    view.update(runtime="7a", mode="openai", phone_route=selection)
    page.route("**/runs/queue", lambda route: route.fulfill(json=view))
    start(page, "가상 문의")
    view.update(
        status="waiting_approval",
        approval={
            "approval_id": "a1",
            "status": "pending",
            "expires_at": "2030-04-08T12:00:00Z",
            "action": {
                "tool_name": "make_phone_call",
                "operation_id": "c1",
                "arguments": {"phone_number": "01000000000", "objective": "가상 문의"},
            },
        },
    )
    emit(page, "approval", {"approval_id": "a1"})
    lookups = []

    def delayed(route):
        lookups.append(route.request.method)
        if len(lookups) <= 21:
            route.fulfill(status=404, json={})
            return
        route.fulfill(
            json={
                "id": "c1",
                "phone_route": selection,
                "approval": "consumed",
                "status": "IN_PROGRESS",
                "finished": False,
                "destination": "01000000000",
                "details": {"objective": "가상 문의"},
            }
        )

    page.route("**/runs/queue/phone-kat/c1", delayed)
    page.evaluate("""() => {
        const wait = window.setTimeout;
        window.setTimeout = (fn, ms, ...args) => wait(fn, [500, 2500].includes(ms) ? 10 : ms, ...args);
    }""")
    page.get_by_role("button", name="전화 걸기", exact=True).click()
    expect(page.get_by_role("button", name="전화 끊기", exact=True)).to_be_visible()
    assert len(lookups) > 21 and set(lookups) == {"GET"}
    assert decisions == [
        {
            "approval_id": "a1",
            "approve": True,
            "edits": {"objective": "가상 문의", "conditions": "", "restrictions": ""},
        }
    ]
