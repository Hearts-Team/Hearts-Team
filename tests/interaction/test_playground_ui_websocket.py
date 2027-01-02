"""실제 Chromium에서 Playground WebSocket 동기화·명령 확인·재접속과 SSE 폴백을 검증한다."""

from uuid import UUID

import pytest

from .test_playground_ui import (
    apply_frame,
    emit,
    enable_queue,
    reload_playground,
    sent_command,
    socket_frame,
    socket_greeting,
    socket_hello,
    start_socket,
)
from .test_playground_ui import browser as browser
from .test_playground_ui import playground as playground
from .test_playground_ui import websocket as websocket

pytestmark = pytest.mark.chromium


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
