"""Playground 도구 조회는 모델 송신과 브라우저 화면만 대체하고 실제 사용자 범위로 실행한다."""

import asyncio
import json
from datetime import datetime
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.contracts.agenda import AgendaWrite
from app.core.config import LUNA_MODEL_ID as LUNA
from app.core.config import OPENAI_MODEL_ID as TERRA
from app.developer_openapi import SCHEMA_PATH
from app.integration.agenda import Agenda
from app.integration.connectors.schedule import SEOUL
from app.interaction.computer_use import transport
from app.memory import conversation
from app.playground import scope_for
from app.runtime.checkpoint import RUNS
from tests.interaction.computer_use.test_read_tools import DOCUMENT, Pages

from .api_helpers import issue, local_client, login, shared_client, stream_result, wait_for_run
from .openai_helpers import call, response
from .test_bedrock import aws_client as aws_client
from .test_bedrock import response as bedrock_response
from .test_playground_gateway import offline as offline
from .test_playground_gateway import request
from .test_playground_hybrid import NONE
from .test_playground_hybrid import wire as wire
from .test_playground_queue import QUEUE, assert_completed_turns, turns
from .test_playground_queue import postgres as postgres
from .test_playground_websocket import SESSION, connect, result, snapshot
from .test_run_records import rows as record_rows

TOOLS = "/runs/tools"
TITLE = f"{DOCUMENT} 문서 제목 알려줘"


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    monkeypatch.setattr(transport, "start_egress", AsyncMock(return_value=None))


def tools(text=TITLE, **options):
    return request(text, agent_loop="7c-tools", **options)


def begin(client, body, headers=None):
    route = QUEUE if body.get("runtime") == "7a" else TOOLS
    start = client.post(route, json=body, headers=headers)
    assert start.status_code == 202
    view = start.json()
    assert view["agent_loop"] == "7c-tools" and view["mode"] == body["mode"]
    assert view.get("llm_gateway") == body.get("llm_gateway")
    assert view.get("runtime") == body.get("runtime")
    return "/runs/" + view["run_id"]


def plan(body, *choices):
    part = {"text": body["message"], "choices": list(choices), "remainder": "none"}
    args = {"parts": [part]}
    if body.get("llm_gateway") == "hybrid":
        args["review"] = {"code": "none", "targets": []}
    return args


@pytest.mark.parametrize(
    ("policy", "model"),
    [(None, TERRA), ("auto", LUNA), ("luna", LUNA), ("terra", TERRA), ("hybrid", LUNA)],
)
def test_public_title_uses_one_plan_and_the_requested_page(
    client, api, budget_path, monkeypatch, policy, model
):
    pages = Pages(monkeypatch, [{}], [])
    sent, replies = api
    body = tools(llm_gateway=policy) if policy else tools()
    replies.append(response(call("ReadPlan", **plan(body, "문서 제목")), model=model))
    path = begin(client, body)
    view = wait_for_run(client, path, "completed")
    assert view["agent_loop"] == "7c-tools" and view.get("llm_gateway") == policy
    assert "Installation" in view["message"] and DOCUMENT in view["message"]
    assert view["summary"]["model_calls"] == view["summary"]["tool_calls"] == 1
    events = client.get(path + "/events").text
    assert stream_result(events) == view and "private-" not in events
    assert begin(client, body) == path
    changed = body | {"llm_gateway": "auto" if policy != "auto" else "luna"}
    assert client.post(TOOLS, json=changed).status_code == 409
    if not policy:
        regular = request(TITLE, request_id=body["request_id"])
        for route in ("/runs", "/runs/read"):
            assert client.post(route, json=regular).status_code == 409
    assert pages.commands == ["open"] and pages.driver.action == {"action": "open", "url": DOCUMENT}
    assert [p["model"] for p in sent] == [model]
    assert [t["name"] for t in sent[0]["tools"]] == ["ReadPlan"]
    assert json.loads(sent[0]["input"][1]["content"])["options"] == ["문서 제목"]


def test_bedrock_can_read_installation_without_openai_gateway(client, aws_client, api, monkeypatch):
    pages = Pages(monkeypatch, [{"text": "pip install sample"}], [])
    body = tools(f"{DOCUMENT} 설치 명령어 알려줘", mode="bedrock")
    converse = aws_client.return_value.converse
    use = {"toolUseId": "plan", "name": "ReadPlan", "input": plan(body, "설치 명령")}
    converse.return_value = bedrock_response({"toolUse": use}, "tool_use")
    assert client.post(TOOLS, json=body | {"llm_gateway": "auto"}).status_code == 422
    view = wait_for_run(client, begin(client, body), "completed")
    assert "pip install sample" in view["message"] and pages.commands == ["open"]
    assert converse.call_count == 1 and not api[0]


def test_cancel_during_planning_stops_before_opening_and_notifies_7b(client, monkeypatch, wire):
    pages = Pages(monkeypatch, [], [])
    sent, replies = wire
    started, resume = Event(), asyncio.Event()
    replies.append((TERRA, ["문서 제목"], None, started, resume))
    body = tools()
    path = begin(client, body)
    try:
        assert started.wait(5) and begin(client, body) == path
        with connect(client) as socket:
            ids, _ = snapshot(socket, path.split("/")[-1], "running")
            cancelled = client.post(path + "/cancel").raise_for_status().json()
            assert cancelled["status"] == "cancelled" and cancelled["summary"]["tool_calls"] == 0
            result(socket, ids, "cancelled")
    finally:
        client.portal.call(resume.set)
    assert stream_result(client.get(path + "/events").text) == cancelled
    assert len(sent) == 1 and not pages.commands


def clarify(client, replies, body, headers=None):
    part = {"text": body["message"], "choices": [], "remainder": "unclear"}
    replies.append(response(call("ReadPlan", parts=[part])))
    path = begin(client, body, headers)
    question = wait_for_run(client, path, "waiting_clarification")["clarification"]
    option = question["preview"]["options"][0]
    assert option["label"] != "조회하지 않기"
    return path, {"question_id": question["question_id"], "option_id": option["id"]}


@pytest.mark.runtime_db
def test_queued_document_resumes_once_without_changing_loop_or_runtime(postgres, api, monkeypatch):
    pages = Pages(monkeypatch, [{}], [])
    body = tools(runtime="7a")
    with local_client() as client:
        path, answer = clarify(client, api[1], body)
        assert begin(client, body) == path
        assert client.post(QUEUE, json=body | {"agent_loop": "7c"}).status_code == 409
        direct = {key: value for key, value in body.items() if key != "runtime"}
        assert client.post(TOOLS, json=direct).status_code == 409
        assert not pages.commands
        assert client.post(path + "/answer", json=answer).status_code == 200
        assert client.post(path + "/answer", json=answer).status_code == 409
        view = wait_for_run(client, path, "completed", timeout=10)
        assert view["agent_loop"] == "7c-tools" and view["runtime"] == "7a"
        assert "Installation" in view["message"] and begin(client, body) == path
        assert stream_result(client.get(path + "/events").text) == view
    assert len(api[0]) == 1 and pages.commands == ["open"]
    assert_completed_turns(postgres, body, 2)


def test_cancel_after_clarification_clears_browser_preview(client, api, monkeypatch):
    cancel_browser_after_answer(client, api, monkeypatch)


@pytest.mark.runtime_db
def test_queued_browser_cancellation_clears_preview_and_releases_both_turns(
    postgres, api, monkeypatch
):
    with local_client() as client:
        cancel_browser_after_answer(client, api, monkeypatch, runtime="7a")
    rows = turns(postgres)
    assert len({row["task_id"] for row in rows}) == len(rows) == 2
    assert all(row["entry_id"] and row["state"] == "ended" and row["released"] for row in rows)


def cancel_browser_after_answer(client, api, monkeypatch, **options):
    started, stopped = Event(), Event()
    pages = Pages(monkeypatch, [{"links": []}], [])

    async def pause(*args, **kwargs):
        started.set()
        try:
            await asyncio.wait_for(asyncio.Future(), timeout=10)
        finally:
            stopped.set()

    pages.choose.side_effect = pause
    body = tools(f"{DOCUMENT} 설치 명령", **options)
    listeners = client.app_state["storage"].evidence_listeners
    before = list(listeners)
    path, answer = clarify(client, api[1], body)
    assert client.post(path + "/answer", json=answer).status_code == 200
    assert started.wait(5)
    preview = client.get(path + "?after=0").json()
    assert preview["jpeg"] == "private-frame" and preview["frame"] == 1
    assert client.get(path + "?after=1").json()["jpeg"] is None
    cancelled = client.post(path + "/cancel").raise_for_status().json()
    assert cancelled["status"] == "cancelled" and cancelled["agent_loop"] == "7c-tools"
    assert cancelled.get("runtime") == body.get("runtime")
    assert stopped.wait(5) and pages.commands == ["open"]
    assert client.get(path + "?after=0").json()["jpeg"] is None and listeners == before
    assert "private-frame" not in client.get(path + "/events").text


@pytest.mark.runtime_db
@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("consent", ["late", "renewed", "continuous"])
def test_record_consent_must_cover_the_whole_calendar_read(
    postgres, proxy, engine, api, queued, consent
):
    with shared_client(proxy) as client:
        me = issue(client, uuid4().hex)
        login(client, me)
        storage = client.app_state["storage"]
        owner = scope_for("session", me["developer"])
        item = AgendaWrite(title="합성 회의", deadline="2034-04-15T16:45:00Z")
        client.portal.call(Agenda(storage.store, owner).put, uuid4(), item)

        def decide(agreed):
            reply = client.put("/runs/record-consent", headers=SESSION, json={"agreed": agreed})
            assert reply.raise_for_status().json()["agreed"] is agreed

        if consent != "late":
            decide(True)
        body = tools("2034-04-16 내 일정 알려줘")
        if queued:
            body["runtime"] = "7a"
        path, answer = clarify(client, api[1], body, SESSION)
        if consent == "renewed":
            decide(False)
        if consent != "continuous":
            decide(True)
        assert client.post(path + "/answer", json=answer, headers=SESSION).status_code == 200
        view = wait_for_run(client, path, "completed", timeout=10)
        assert "합성 회의" in view["message"]
        run_id = UUID(view["run_id"])
        rows = client.portal.call(record_rows, storage, run_id)
        if consent == "continuous":
            assert rows[0]["kind"] == "request" and rows[-1]["kind"] == "end"
            assert rows[-1]["data"]["message"] == view["message"]
        else:
            assert rows == []
        decide(False)
        assert client.portal.call(record_rows, storage, run_id) == []


@pytest.mark.runtime_db
def test_calendar_changed_while_waiting_cannot_be_queried_with_stale_choice(reopen, api):
    with local_client() as client:
        storage = client.app_state["storage"]
        before = list(storage.evidence_listeners)
        path, answer = clarify(client, api[1], tools("내일 내 일정 알려줘"))
        client.portal.call(storage.evidence_changed, scope_for("local", "local"))
        assert client.post(path + "/answer", json=answer).status_code == 200
        view = wait_for_run(client, path, "failed")
        assert view["summary"]["tool_calls"] == 0 and len(api[0]) == 1
        assert storage.evidence_listeners == before


def test_expiring_a_question_releases_the_registration_without_running_tools(client, api):
    storage = client.app_state["storage"]
    before = list(storage.evidence_listeners)
    path, _ = clarify(client, api[1], tools())
    run = client.app_state["runs"][UUID(path.split("/")[-1])]
    client.portal.call(run._expire_question)
    view = wait_for_run(client, path, "cancelled")
    assert view["summary"]["tool_calls"] == 0 and storage.evidence_listeners == before


def test_normalized_public_root_has_no_frame_after_result_publication(client, api, monkeypatch):
    pages = Pages(monkeypatch, [{"url": "https://example.com/"}], [])
    publishing, resume = Event(), asyncio.Event()

    async def delay(*args):
        publishing.set()
        await asyncio.wait_for(resume.wait(), timeout=10)

    monkeypatch.setattr(client.app_state["storage"].activities, "record", delay)
    body = tools("https://EXAMPLE.com:443 문서 제목 알려줘")
    api[1].append(response(call("ReadPlan", **plan(body, "문서 제목"))))
    path = begin(client, body)
    try:
        assert publishing.wait(5)
        view = client.get(path + "?after=0").raise_for_status().json()
        assert view["status"] == "completed" and view["frame"] == 1 and view["jpeg"] is None
        assert pages.commands == ["open"] and "https://example.com/" in view["message"]
    finally:
        client.portal.call(resume.set)


def test_redirected_page_cannot_prove_the_requested_title(client, api, monkeypatch):
    pages = Pages(monkeypatch, [{"url": DOCUMENT + "/elsewhere"}], [{"action": "done"}])
    body = tools()
    api[1].append(response(call("ReadPlan", **plan(body, "문서 제목"))))
    view = wait_for_run(client, begin(client, body), "failed")
    assert pages.commands == ["open"] and "Installation" not in view["message"]


def test_web_only_and_no_fallback_to_other_loops(proxy, engine, api):
    with shared_client(proxy) as client:
        key = issue(client)
        auth = {"X-API-Key": key["api_key"]}
        body = tools()
        assert "7c-tools" not in client.get(SCHEMA_PATH).text
        assert "read_tools" not in client.get("/api/config", headers=auth).json()
        assert client.post("/api" + TOOLS, headers=auth, json=body).status_code in {404, 405}
        assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        assert client.post(TOOLS, headers=SESSION, json=body).status_code == 401
        login(client, key)
        for route in ("/runs", "/runs/read", "/runs/gateway"):
            req = body | {"llm_gateway": "auto"} if route.endswith("gateway") else body
            assert client.post(route, headers=SESSION, json=req).status_code == 422
        assert not client.app_state["runs"] and not api[0]


def test_unavailable_or_unregistered_requests_never_reach_the_model(client, api, monkeypatch):
    monkeypatch.setenv("HEARTS_BROWSER", "0")
    assert client.get("/config").json()["read_tools"] == {"browser": False, "calendar": False}
    assert client.post(TOOLS, json=tools()).status_code == 503
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    assert client.get("/config").json()["read_tools"] == {"browser": True, "calendar": False}
    body = tools()
    queued = body | {"runtime": "7a"}
    assert client.post(TOOLS, json=queued).status_code == 422
    assert client.post(QUEUE, json=queued).status_code == 503
    for change in (
        {"mode": "mock"},
        {"mode": "bedrock", "llm_gateway": "hybrid"},
        {"previous_run_id": str(uuid4())},
    ):
        assert client.post(QUEUE, json=queued | change).status_code == 422
    for field in ("agent_loop", "mode", "request_id", "message"):
        missing = body.copy()
        del missing[field]
        assert client.post(TOOLS, json=missing).status_code == 422
    for change in (
        {"agent_loop": "7c"},
        {"mode": "mock"},
        {"request_id": "private-identifier"},
        {"previous_run_id": str(uuid4())},
        {"files": [str(uuid4())]},
        {"voice": True},
        {"llm_gateway": "custom"},
        {"message": "내일 내 일정 알려줘"},
        {"message": "문서 제목 알려줘"},
        {"message": "http://example.com/ 문서 제목"},
        {"message": f"{DOCUMENT}?q=private-value 문서 제목"},
        {"message": f"{DOCUMENT}#fragment 문서 제목"},
        {"message": f"{DOCUMENT} https://example.org/ 문서 제목"},
        {"message": f"{DOCUMENT}문서 제목"},
        {"message": f"{DOCUMENT} 문서 제목과 주문해줘"},
    ):
        reply = client.post(TOOLS, json=body | change)
        assert reply.status_code == 422 and "private-" not in reply.text
    assert not api[0] and not client.app_state["runs"]


@pytest.mark.runtime_db
@pytest.mark.parametrize("queued", [False, True])
def test_personal_calendar_uses_web_scope_without_exposing_titles_to_models(
    proxy, engine, postgres, wire, monkeypatch, run_logs, queued
):
    pages = Pages(monkeypatch, [{}], [])
    # 혼합 계획이 자체 SDK 클라이언트를 닫은 뒤 다음 요청도 새 클라이언트를 연다.
    sent, replies = wire
    monkeypatch.setattr(conversation, "now", lambda: datetime(2034, 4, 15, 0, 30, tzinfo=SEOUL))
    with shared_client(proxy) as client:
        me, other = (issue(client, uuid4().hex) for _ in range(2))
        store = client.app_state["storage"].store
        for kind, key, title in (
            ("session", me, "비공개 회의"),
            ("session", other, "타인 회의"),
            ("api", me, "앱 전용 회의"),
        ):
            owner = scope_for(kind, key["developer"])
            item = AgendaWrite(title=title, deadline="2034-04-15T16:45:00Z")
            client.portal.call(Agenda(store, owner).put, uuid4(), item)
        login(client, me)
        assert client.get("/config").json()["read_tools"] == {"browser": True, "calendar": True}
        body = tools(f"{DOCUMENT} 문서 제목과 내일 내 일정 알려줘")
        if queued:
            body.update(runtime="7a", llm_gateway="hybrid")
        replies.append(
            (LUNA if queued else TERRA, ["문서 제목", "내일 내 일정"], NONE if queued else None)
        )
        path = begin(client, body, SESSION)
        view = wait_for_run(client, path, "completed")
        if queued:
            assert view["runtime"] == "7a" and view["llm_gateway"] == "hybrid"
            assert sent[0]["model"] == LUNA and begin(client, body, SESSION) == path
        assert "Installation" in view["message"] and '01:45 마감 · "비공개 회의"' in view["message"]
        assert view["summary"]["tool_calls"] == 2 and view["summary"]["model_calls"] == 1
        assert pages.commands == ["open"] and "일정" not in pages.driver.planner.goal
        timeline = client.get(path + "/timeline").json()
        assert timeline["view"] == stream_result(client.get(path + "/events").text) == view
        assert "타인 회의" not in str(timeline) and "앱 전용 회의" not in str(timeline)
        assert client.portal.call(store.aget, RUNS, view["run_id"]) is None
        # 웹 소유자가 별도로 동의하지 않은 실행은 개선용 원문 기록도 남기지 않는다.
        assert (
            client.portal.call(record_rows, client.app_state["storage"], UUID(view["run_id"])) == []
        )

        login(client, other)
        for suffix in ("", "/timeline", "/events"):
            assert client.get(path + suffix).status_code == 404
        monkeypatch.setenv("HEARTS_BROWSER", "0")
        assert client.get("/config").json()["read_tools"] == {"browser": False, "calendar": True}
        agenda = tools("2034-04-16 내 일정 알려줘")
        replies.append((TERRA, ["2034-04-16 내 일정"], None))
        second = wait_for_run(client, begin(client, agenda, SESSION), "completed")
        assert "타인 회의" in second["message"] and "비공개 회의" not in str(second)
        partial = tools(f"{DOCUMENT} 문서 제목과 내일 내 일정 알려줘")
        replies.append((TERRA, ["내일 내 일정"], None))
        result_view = wait_for_run(client, begin(client, partial, SESSION), "partial_failed")
        assert (
            "타인 회의" in result_view["message"] and "Installation" not in result_view["message"]
        )
        assert result_view["summary"]["tool_calls"] == 1 and pages.commands == ["open"]
        assert len(sent) == 3
        outside = str((sent, timeline["events"], run_logs()))
        assert all(title not in outside for title in ("비공개 회의", "타인 회의", "앱 전용 회의"))
    if queued:
        assert_completed_turns(postgres, body, 1)
        stored = str(turns(postgres))
        assert DOCUMENT not in stored and "비공개 회의" not in stored
