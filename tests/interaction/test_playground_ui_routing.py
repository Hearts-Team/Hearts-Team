"""실제 Chromium에서 Playground 루프·Gateway·브라우저 세션과 7a 큐·모의 전화 화면을 검증한다."""

from urllib.parse import urlsplit
from uuid import UUID

import pytest

from .test_playground_ui import (
    apply_frame,
    emit,
    enable_queue,
    reload_playground,
    socket_hello,
    start,
    start_socket,
)
from .test_playground_ui import browser as browser
from .test_playground_ui import playground as playground
from .test_playground_ui import websocket as websocket

pytestmark = pytest.mark.chromium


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
