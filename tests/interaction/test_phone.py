"""외부 전화망, 개인 번호, 실제 키 없이 발신 및 취소를 확인한다."""

import asyncio
import json
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool

from app.contracts import ApprovalStatus, Scope, ToolOutcome
from app.contracts.interfaces import StepDriver
from app.integration.connectors.kat import CallSpec, KatClient, KatSettings, normalize
from app.interaction import phone
from app.interaction.computer_use import agent
from app.interaction.phone import PhoneService
from app.playground import install_playground
from app.runtime import checkpoint, runs
from app.runtime.steps import validate_arguments


class FakeKat:
    def __init__(self):
        self.agents = []
        self.tools = []
        self.dials = []
        self.events = []
        self.request_id = str(uuid4())
        self.state = "ACCEPTED"
        self.timeout = False

    def __call__(self, req):
        path = req.url.path
        self.events.append((req.method, path))
        assert req.url.host == "api.katcloud.kr" and req.headers["x-api-key"] == "fake"
        body = json.loads(req.content) if req.content else None
        result = None
        if path == "/group":
            result = [{"id": 1, "channelId": 2, "status": "ACTIVE"}]
        elif path == "/group/1/agent":
            if req.method == "POST":
                result = {**body, "id": 3}
                self.agents.append(result)
            else:
                result = self.agents
        elif path == "/group/1/agent/3/tool":
            if req.method == "POST":
                assert body.pop("authSecret") == "z" * 40
                result = {**body, "id": 4, "hasAuthSecret": True}
                self.tools.append(result)
            else:
                result = self.tools
        elif path.startswith("/group/1/ai-outbound/calls"):
            if path.endswith("/calls"):
                self.dials.append(body)
                assert req.headers["Idempotency-Key"] == body["inputs"]["operationId"]
                if self.timeout:
                    raise httpx.ReadTimeout("do not leak")
            elif path.endswith("/termination"):
                assert req.method == "POST" and body is None
                self.state = "CANCELED"
            else:
                assert path.endswith(self.request_id)
            result = {
                "requestId": self.request_id,
                "status": self.state,
                "callHistoryId": "history",
                **getattr(self, "timing", {}),
            }
        else:
            pytest.fail(path)
        return httpx.Response(200, json={"code": "0", "result": result})


@pytest.fixture
def fake():
    return FakeKat()


@pytest.fixture
def client(monkeypatch, fake):
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", "z" * 40)
    app = FastAPI()
    install_playground(app, shared=False)
    app.state.phone.client.transport = httpx.MockTransport(fake)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as c:
        yield c


def prepare(client):
    draft = client.post(
        "/phone-calls",
        json={
            "phone_number": "+82 10-0000-0000",
            "objective": "영업시간 문의",
            "restrictions": "예약 금지",
        },
    )
    assert draft.status_code == 201
    assert draft.json()["destination"] == "01000000000" and draft.json()["status"] == "PENDING"
    return "/phone-calls/" + draft.json()["id"]


def test_setup_once_and_end(client, fake, run_logs):
    for _ in range(2):
        path = prepare(client)
        fake.state = "ACCEPTED"
        assert (
            client.post(path + "/decision", json={"approve": True}).json()["status"] == "ACCEPTED"
        )
        assert client.post(path + "/decision", json={"approve": True}).status_code == 409
        fake.state = "IN_PROGRESS"
        assert client.get(path).json()["status"] == "IN_PROGRESS"
        assert client.post(path + "/end").json()["status"] == "CANCELED"
    assert len(fake.agents) == len(fake.tools) == 1
    assert len(fake.dials) == 2
    logs = run_logs()
    assert [r["status"] for r in logs if r["stage"] == "phone_dial"] == [
        "started",
        "completed",
        "started",
        "completed",
    ]
    assert all(item not in str(logs) for item in ["01000000000", "예약 금지", fake.request_id])
    agent = fake.agents[0]
    assert (agent["language"], agent["voice"], agent["liveModel"]) == (
        "KO",
        "HIGH_FEMALE",
        "gemini-4-live",
    )
    assert fake.tools[0]["inputBindings"]["operationId"]["source"] == "OUTBOUND_INPUT"
    for dial in fake.dials:
        assert dial["record"] is False and dial["timeLimit"] == 180
        assert dial["destination"] == "01000000000" and dial["callerChannelId"] == 2
        assert dial["inputs"]["restrictions"] == "예약 금지"


def test_local_call_removed_after_two_hours(fake):
    async def scenario():
        service = PhoneService(KatClient(KatSettings("fake"), httpx.MockTransport(fake)))
        owner = Scope(user_id=uuid4(), assistant_id=uuid4())
        draft = await service.prepare(owner, CallSpec(phone_number="01000000000", objective="시험"))
        call = service.owned(owner, draft.id)
        remaining = call._retention.when() - asyncio.get_running_loop().time()
        assert 7190 < remaining <= 7200
        service._schedule_expiry(call, datetime.now(UTC) - timedelta(hours=2))
        assert draft.id not in service.calls
        assert await service.store.aget(phone.CALLS, str(draft.id)) is None
        assert not fake.events

    asyncio.run(scenario())


def test_phone_draft_ignores_model_supplied_action(fake):
    service = PhoneService(KatClient(KatSettings("fake"), httpx.MockTransport(fake)))
    tool = phone.phone_tool(service).tool
    inferred = StructuredTool.from_function(coroutine=tool.coroutine)
    public = tool.tool_call_schema.model_json_schema()
    assert public == inferred.tool_call_schema.model_json_schema()
    assert "action" not in public["properties"]
    args = {"phone_number": "02-000-0000", "objective": "영업시간 문의"}
    forged = {"operation_id": str(uuid4()), "arguments": {"phone_number": "070-0000-0000"}}
    checked = validate_arguments(tool, {**args, "action": forged})
    assert checked.model_dump() == {**args, "conditions": "", "restrictions": ""}
    assert not fake.events


def test_no_bypass(client, fake):
    assert (
        client.post("/phone-calls", json={"objective": "테스트", "destination": "112"}).status_code
        == 422
    )
    path = prepare(client)
    for payload in [{"approve": "true"}, {"approve": True, "objective": "변경"}]:
        assert client.post(path + "/decision", json=payload).status_code == 422
    assert (
        client.post(
            path + "/decision", json={"approve": True}, headers={"Origin": "https://example.org"}
        ).status_code
        == 403
    )
    assert client.post(path + "/decision", json={"approve": False}).json()["finished"]
    assert client.post(path + "/decision", json={"approve": True}).status_code == 409
    path = prepare(client)
    service = client.app.state.phone
    op = UUID(path.split("/")[-1])
    with pytest.raises(HTTPException) as denied:
        service.owned(Scope(user_id=uuid4(), assistant_id=uuid4()), op)
    assert denied.value.status_code == 404
    call = service.calls[op]
    call.approval = call.approval.model_copy(
        update={"expires_at": datetime.now(UTC) - timedelta(minutes=1)}
    )
    assert client.post(path + "/decision", json={"approve": True}).status_code == 409
    assert not fake.events


def sample_report(path):
    headers = {
        "Authorization": "Bearer " + "z" * 40,
        "X-Zerocall-Agent-Id": "3",
        "X-Zerocall-Call-Id": "history",
        "Idempotency-Key": "example",
    }
    body = {"operationId": path.split("/")[-1], "outcome": "ANSWERED", "summary": "오후 6시까지"}
    return headers, body


def test_phone_models_hide_private_text_without_changing_call_data(client, fake):
    details = {
        "phone_number": "01000000000",
        "objective": "가상 문의",
        "conditions": "가상 조건",
        "restrictions": "가상 제한",
    }
    draft = client.post("/phone-calls", json=details).json()
    assert draft["details"] == details and not fake.dials
    path = "/phone-calls/" + draft["id"]
    client.post(path + "/decision", json={"approve": True}).raise_for_status()
    headers, report = sample_report(path)
    client.post("/kat/result", json=report, headers=headers).raise_for_status()
    fake.state = "COMPLETED"
    view = phone.CallView.model_validate(client.get(path).json())
    saved = client.app.state.phone.calls[view.id]

    for model in (view.details, view.result, view, saved):
        for private in (*details.values(), report["summary"]):
            assert private not in str(model) and private not in repr(model)
    assert view.destination == details["phone_number"]
    assert view.details.model_dump() == saved.approval.action.arguments == details
    assert view.result.model_dump(mode="json") == report


def test_report_auth_and_replay(client, fake):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True})
    headers, body = sample_report(path)
    assert client.post("/kat/result", json=body).status_code == 401
    assert (
        client.post(
            "/kat/result", json=body, headers=headers | {"X-Zerocall-Call-Id": "other"}
        ).status_code
        == 404
    )
    for _ in range(2):
        assert client.post("/kat/result", json=body, headers=headers).json() == {"ok": True}
    assert (
        client.post("/kat/result", json=body | {"summary": "변경"}, headers=headers).status_code
        == 409
    )
    fake.state = "COMPLETED"
    assert client.get(path).json()["result"] == body


def test_report_rejection_logs_reason_without_values(client, fake, caplog):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True})
    headers, body = sample_report(path)
    caplog.set_level("WARNING", logger="app.interaction.phone")
    bad = body | {"summary": "", "alternatives": ["오전 9시 010-0000-0000"]}
    assert client.post("/kat/result", json=bad, headers=headers).status_code == 400
    assert (
        client.post(
            "/kat/result", json=body, headers=headers | {"Idempotency-Key": " "}
        ).status_code
        == 404
    )
    assert client.post("/kat/result", json=body).status_code == 401
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("KAT 결과 거절")]
    assert lines[0].startswith("KAT 결과 거절 400 (format ")
    assert "summary:string_too_short" in lines[0]
    assert lines[1:] == ["KAT 결과 거절 404 (headers)", "KAT 결과 거절 401 (auth)"]
    logged = " ".join(lines) + caplog.text
    for secret in ("010-0000-0000", "오전 9시", "z" * 40, path.split("/")[-1], "history"):
        assert secret not in logged


@pytest.mark.parametrize("committed", [False, True], ids=["write-failed", "ack-lost"])
def test_report_retry_requires_saved_result(client, fake, monkeypatch, committed):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True}).raise_for_status()
    headers, body = sample_report(path)
    service = client.app.state.phone
    store = service.store
    put = store.aput

    async def interrupted(self, *args, **kwargs):
        if committed:
            await put(*args, **kwargs)
        raise TimeoutError("private storage error")

    with monkeypatch.context() as patch:
        patch.setattr(type(store), "aput", interrupted)
        first = client.post("/kat/result", headers=headers, json=body)
        assert first.status_code == (200 if committed else 503)
        assert "private storage error" not in first.text
        snapshot = client.portal.call(store.aget, phone.CALLS, body["operationId"])
        assert snapshot.value["report"] == (body if committed else None)
        assert client.get(path).json()["result"] is None

    assert client.post("/kat/result", headers=headers, json=body).status_code == 200
    restored = PhoneService(service.client)
    client.portal.call(restored.restore, store)
    stored = restored.calls[UUID(body["operationId"])]
    assert stored.report.model_dump(mode="json") == body
    assert stored.history_id == "history"
    assert stored.view(restored.client).result is None
    fake.state = "COMPLETED"
    assert client.portal.call(restored.refresh, stored).result.model_dump(mode="json") == body
    assert len(fake.dials) == 1


@pytest.mark.parametrize("disconnect", [False, True])
def test_concurrent_reports_wait_for_one_write(client, fake, monkeypatch, disconnect):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True}).raise_for_status()
    headers, body = sample_report(path)
    service = client.app.state.phone
    call = service.calls[UUID(body["operationId"])]
    put = service.store.aput

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        writes = 0

        async def slow_write(self, *args, **kwargs):
            nonlocal writes
            writes += 1
            started.set()
            await release.wait()
            await put(*args, **kwargs)

        patch.setattr(type(service.store), "aput", slow_write)
        app = FastAPI()
        app.post("/kat/result")(service.receive)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as api:

            def send(payload):
                return asyncio.create_task(api.post("/kat/result", headers=headers, json=payload))

            first = send(body)
            await asyncio.wait_for(started.wait(), 2)
            retry = send(body)
            conflict = send(body | {"summary": "다른 결과"})
            try:
                if disconnect:
                    first.cancel()
                await asyncio.sleep(0)
                assert not retry.done() and not conflict.done()
                assert call.report is None
                assert call.view(service.client).result is None
            finally:
                release.set()
            if disconnect:
                with pytest.raises(asyncio.CancelledError):
                    await first
            else:
                assert (await first).status_code == 200
            assert (await retry).status_code == 200
            assert (await conflict).status_code == 409
            assert writes == 1

    with monkeypatch.context() as patch:
        client.portal.call(scenario)
    snapshot = client.portal.call(service.store.aget, phone.CALLS, body["operationId"])
    assert snapshot.value["report"] == body
    assert client.get(path).json()["result"] is None
    fake.state = "COMPLETED"
    assert client.get(path).json()["result"] == body
    assert len(fake.dials) == 1


def test_uncertain_write_survives_status_refresh(client, fake, monkeypatch):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True}).raise_for_status()
    headers, body = sample_report(path)
    service = client.app.state.phone
    store = service.store
    put = store.aput

    async def lost_ack(self, *args, **kwargs):
        await put(*args, **kwargs)
        patch.setattr(type(store), "aget", AsyncMock(side_effect=TimeoutError))
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(type(store), "aput", lost_ack)
        assert client.post("/kat/result", headers=headers, json=body).status_code == 503
        call = service.calls[UUID(body["operationId"])]
        assert call.report is None

    # 대기 중 첫 조회까지 실패해도 기존 보고를 복원한 뒤 종료 상태를 기록한다.
    fake.state = "COMPLETED"
    committed = client.portal.call(store.aget, phone.CALLS, body["operationId"])
    with monkeypatch.context() as patch:
        patch.setattr(phone, "POLL_SECONDS", 0.01)
        patch.setattr(type(store), "aget", AsyncMock(side_effect=[TimeoutError(), committed]))
        result = client.portal.call(service.wait_for_result, call)
    assert result.data["summary"] == body["summary"]
    stored = client.portal.call(store.aget, phone.CALLS, body["operationId"])
    assert stored.value["report"] == body
    assert stored.value["receipt"]["status"] == "COMPLETED"


@pytest.mark.parametrize("status", ["NO_ANSWER", "BUSY", "FAILED", "COMPLETED"])
def test_termination_is_not_confirmation(client, fake, status):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True})
    fake.state = status
    for _ in range(2):
        result = client.get(path).json()
        assert result["status"] == status and result["finished"] and result["result"] is None
    assert len(fake.dials) == 1


def test_lost_response(client, fake):
    path = prepare(client)
    fake.timeout = True
    result = client.post(path + "/decision", json={"approve": True})
    assert result.json()["status"] == "UNKNOWN" and "do not leak" not in result.text
    assert client.post(path + "/decision", json={"approve": True}).status_code == 409
    assert len(fake.dials) == 1


def test_api_key_only_and_concurrent_approval(fake):
    async def check():
        service = PhoneService(KatClient(KatSettings("fake"), httpx.MockTransport(fake)))
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        draft = await service.prepare(
            scope, CallSpec(phone_number="070-0000-0000", objective="안내")
        )
        call = service.owned(scope, draft.id)
        results = await asyncio.gather(
            service.decide(call, True), service.decide(call, True), return_exceptions=True
        )
        assert sum(isinstance(x, HTTPException) for x in results) == 1
        assert not draft.reporting and len(fake.dials) == 1 and not fake.tools

    asyncio.run(check())


def wait_run(client, path, status):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        view = client.get(path).json()
        if view["status"] == status:
            return view
        time.sleep(0.01)
    pytest.fail(f"expected {status}, got {view['status']}")


def start_phone_run(client, monkeypatch, *, browser=False, mixed=False):
    model = Mock()
    model.bind_tools.return_value = model
    calls = [
        {
            "name": "make_phone_call",
            "args": {"phone_number": "02-000-0000", "objective": "영업시간 문의"},
            "id": "call1",
        }
    ]
    web = {"name": "browser_use", "args": {"target": "https://example.com"}, "id": "web"}
    if mixed:
        calls.append(dict(web, id="deferred"))
    replies = [AIMessage(content="", tool_calls=calls)]
    if browser:
        replies.append(AIMessage(content="", tool_calls=[web]))
        monkeypatch.setenv("HEARTS_BROWSER", "1")
    model.ainvoke = AsyncMock(side_effect=[*replies, AIMessage(content="최종 답변")])
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(phone, "POLL_SECONDS", 0.02)
    run = client.post("/runs", json={"message": "전화로 문의한 뒤 https://example.com 확인"}).json()
    path = "/runs/" + run["run_id"]
    waiting = wait_run(client, path, "waiting_approval")
    assert waiting["message"] is None and waiting["summary"] is None
    approval = waiting["approval"]
    assert approval["status"] == "pending"
    assert approval["action"]["arguments"]["phone_number"] == "020000000"
    assert model.ainvoke.await_count == 1
    return model, path, approval


EDITS = {"objective": "세 명 예약 문의", "conditions": "오후 8시", "restrictions": "선결제 금지"}


def decide_run(client, path, approval, approve, edits=None):
    body = {"approval_id": approval["approval_id"], "approve": approve}
    if edits is not None:
        body["edits"] = edits
    return client.post(path + "/decision", json=body)


def wait_call(client, approval):
    path = "/phone-calls/" + approval["action"]["operation_id"]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        response = client.get(path)
        if response.status_code == 200 and response.json()["status"] != "CONSUMED":
            return path
        time.sleep(0.01)
    pytest.fail("통화가 시작되지 않았습니다.")


@pytest.mark.parametrize("mixed", [False, True])
def test_phone_resumes_into_browser(client, monkeypatch, fake, mixed):
    driver = Mock(spec=StepDriver, model_calls=0)
    driver.plan_one.return_value = "open"
    driver.verify_one.return_value = True
    driver.finish.return_value = "공개 웹 결과"
    create = Mock(return_value=driver)
    monkeypatch.setattr(agent, "BrowserDriver", create)
    model, path, approval = start_phone_run(client, monkeypatch, browser=True, mixed=mixed)
    preview = approval["preview"]
    assert preview["title"] == "전화 초안" and preview["approve_label"] == "전화 걸기"
    assert preview["fields"][0]["value"] == "020000000"
    assert [item["key"] for item in preview["inputs"]] == list(EDITS)
    assert "요금" in preview["notice"]
    assert not fake.events
    create.assert_not_called()
    other = {"approval_id": str(uuid4())}
    assert decide_run(client, path, other, True).status_code == 409
    assert decide_run(client, path, approval, "true").status_code == 422
    forged = {"approval_id": approval["approval_id"], "approve": True, "preview": preview}
    assert client.post(path + "/decision", json=forged).status_code == 422
    decision = decide_run(client, path, approval, True, EDITS)
    assert decision.status_code == 200
    final = decision.json()["approval"]
    assert final["approval_id"] == approval["approval_id"]
    assert final["preview"] == preview
    assert final["action"] == approval["action"] | {
        "arguments": approval["action"]["arguments"] | EDITS
    }
    assert final["status"] == "approved"
    assert decide_run(client, path, approval, True).status_code == 409
    call = wait_call(client, approval)
    headers, report = sample_report(call)
    for _ in range(2):
        assert client.post("/kat/result", json=report, headers=headers).status_code == 200
    assert client.get(path).json()["status"] == "running"
    assert model.ainvoke.await_count == 1
    create.assert_not_called()
    # 클라이언트가 전화 상태를 폴링하지 않아도 서버가 종료를 확인한다.
    fake.state = "COMPLETED"
    view = wait_run(client, path, "completed")
    assert client.get(call).json()["result"] == report
    assert client.get(call).json()["details"] == final["action"]["arguments"]
    assert fake.dials[0]["inputs"] == EDITS | {"operationId": approval["action"]["operation_id"]}
    assert view["message"] == "최종 답변"
    assert view["summary"]["tool_calls"] == 2
    assert view["summary"]["model_calls"] == 3
    assert len(fake.dials) == 1
    create.assert_called_once()
    driver.act_one.assert_awaited_once()
    driver.finish.assert_awaited_once_with(None)
    driver.close.assert_awaited_once()
    assert phone_result(model) == {
        "outcome": "succeeded",
        "data": {
            "status": "COMPLETED",
            "outcome": "ANSWERED",
            "summary": "오후 6시까지",
            "details": final["action"]["arguments"],
        },
        "error": None,
    }
    assert model.ainvoke.await_args.args[0][-1].text == "공개 웹 결과"
    stream = client.get(path + "/events").text
    assert stream.count("event: approval") == stream.count("event: result") == 1
    assert stream.index("event: approval") < stream.index("browser_use")
    assert "020000000" not in stream.split("event: result")[0]


def phone_result(model):
    messages = model.ainvoke.await_args_list[1].args[0]
    return json.loads(
        next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "call1").text
    )


def approved_run(client, monkeypatch):
    model, path, approval = start_phone_run(client, monkeypatch)
    decide_run(client, path, approval, True).raise_for_status()
    call = wait_call(client, approval)
    return model, path, call, sample_report(call)


def assert_phone_event(client, path, expected, report):
    stream = client.get(path + "/events").text
    events = [json.loads(s[6:]) for s in stream.splitlines() if s.startswith("data: ")]
    assert [(e["event_type"], e["tool_outcome"]) for e in events if "tool_outcome" in e] == [
        ("tool_completed", expected)
    ]
    assert report["summary"] not in stream


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("CONFIRMED", "succeeded"),
        ("DECLINED", "failed"),
        ("ALTERNATIVE", "partial"),
        ("NEEDS_USER", "partial"),
        ("UNKNOWN", "unknown"),
    ],
)
def test_finished_call_and_business_outcome_are_independent(
    client, monkeypatch, fake, reported, expected, run_logs
):
    model, path, call, (headers, report) = approved_run(client, monkeypatch)
    report["outcome"] = reported
    assert client.post("/kat/result", json=report, headers=headers).status_code == 200
    fake.state = "COMPLETED"
    wait_run(client, path, "completed" if expected == "succeeded" else "partial_failed")
    assert len(fake.dials) == 1
    result = phone_result(model)
    assert result["outcome"] == expected and result["data"]["outcome"] == reported
    assert result["data"]["summary"] == report["summary"]
    assert client.get(call).json()["result"] == report
    assert_phone_event(client, path, expected, report)
    # 업무 결과가 UNKNOWN이어도 최종 보고를 받았다면 추가 대기는 없다.
    assert not any(e["stage"] == "phone_result_wait" for e in run_logs())


@pytest.mark.parametrize(
    ("status", "late"),
    [
        ("FAILED", False),
        ("CANCELED", False),
        ("REJECTED", False),
        ("NO_ANSWER", False),
        ("BUSY", False),
        ("FAILED", True),
        ("CANCELED", True),
    ],
)
def test_conflicting_confirmation_survives_restart(client, monkeypatch, fake, status, late):
    model, path, call, (headers, report) = approved_run(client, monkeypatch)
    report.update(outcome="CONFIRMED", summary="예약 확정 TEST-42")
    if late:
        fake.state = status
        wait_run(client, path, "partial_failed")
        first = client.get(call).json()
        assert first["result"] is None and "처리됐는지는 알 수 없습니다" in first["error"]
    assert client.post("/kat/result", json=report, headers=headers).json() == {"ok": True}
    if not late:
        assert client.get(call).json()["result"] is None
        fake.state = status
        wait_run(client, path, "partial_failed")

    # 종료 후에 온 보고는 이미 끝난 실행을 다시 열지 않는다.
    result = phone_result(model)
    assert result["outcome"] == "unknown" and result["data"]["status"] == status
    assert report["summary"] not in str(result) and "CONFIRMED" not in str(result)
    assert_phone_event(client, path, "unknown", report)

    view = client.get(call).json()
    assert view["finished"] and view["status"] == status and view["error"] is None
    assert view["result"]["operationId"] == report["operationId"]
    assert view["result"]["outcome"] == "UNKNOWN"
    assert "확인" in view["result"]["summary"] and report["summary"] not in str(view)

    service = client.app.state.phone
    client.portal.call(service.restore, service.store)
    stored = service.calls[UUID(report["operationId"])]
    assert stored.report.model_dump(mode="json") == report
    assert client.post("/kat/result", json=report, headers=headers).json() == {"ok": True}
    assert client.get(call).json()["result"] == view["result"]
    recovered = client.portal.call(service.recover, stored.approval.action)
    assert recovered.execution_confirmed and recovered.outcome == ToolOutcome.UNKNOWN
    assert report["summary"] not in recovered.model_dump_json()
    assert model.ainvoke.await_count == 2 and len(fake.dials) == 1


def test_invalid_edits_do_not_consume_approval(client, monkeypatch, fake):
    _, path, approval = start_phone_run(client, monkeypatch)
    for edits in [
        {"phone_number": "0200001234"},
        {"objective": "   "},
        {"conditions": "가" * 601},
        {"restrictions": None},
        {"operation_id": str(uuid4())},
        {"tool_name": "other"},
    ]:
        assert decide_run(client, path, approval, True, edits).status_code == 422
    assert decide_run(client, path, approval, False, EDITS).status_code == 422
    assert decide_run(client, path, {"approval_id": str(uuid4())}, True, EDITS).status_code == 409
    assert client.get(path).json()["approval"] == approval
    assert not fake.events


def test_manual_phone_edits_do_not_replace_number_or_call(client, fake):
    path = prepare(client)
    url = path + "/decision"
    for edits in [{"phone_number": "0200001234"}, {"objective": " "}, {"conditions": "가" * 601}]:
        assert client.post(url, json={"approve": True, "edits": edits}).status_code == 422
    assert client.post(url, json={"approve": False, "edits": EDITS}).status_code == 422
    assert not fake.events
    changes = {"conditions": " 오후 8시 ", "restrictions": ""}
    response = client.post(url, json={"approve": True, "edits": changes})
    assert response.status_code == 200
    assert response.json()["details"] == {
        "phone_number": "01000000000",
        "objective": "영업시간 문의",
        "conditions": "오후 8시",
        "restrictions": "",
    }
    assert client.post(url, json={"approve": True, "edits": EDITS}).status_code == 409
    assert len(fake.dials) == 1
    assert fake.dials[0]["inputs"]["operationId"] == path.split("/")[-1]


def test_rejected_phone_keeps_the_original_search(client, monkeypatch, fake):
    from app.integration.connectors import search

    from .computer_use.test_preview import Script, tool

    monkeypatch.setenv("EXA_API_KEY", "fixture-only")
    lookup = AsyncMock(return_value=[search.Result(url="https://example.org/hours")])
    monkeypatch.setattr(search, "search", lookup)
    model = Script(
        tool("web_search", query="공방 운영시간"),
        tool("make_phone_call", phone_number="02-000-0000", objective="영업시간 문의"),
        tool("web_search", query="공방 영업일"),
        AIMessage(content='{"message":"전화하지 않았습니다.","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "운영시간 찾아보고 전화해 줘"}).json()
    path = "/runs/" + run["run_id"]
    view = wait_run(client, path, "waiting_approval")
    decide_run(client, path, view["approval"], False).raise_for_status()
    result = wait_run(client, path, "completed")
    assert result["search"] == view["search"]
    assert result["preview_url"] == "https://example.org/hours"
    lookup.assert_awaited_once_with("공방 운영시간")
    assert not fake.dials


def test_rejected_phone_returns_to_model_without_dial(client, monkeypatch, fake):
    model, path, approval = start_phone_run(client, monkeypatch)
    assert decide_run(client, path, approval, False).status_code == 200
    assert wait_run(client, path, "completed")["message"] == "최종 답변"
    assert phone_result(model)["data"] == {"approval": "rejected"}
    assert "tool_outcome" not in client.get(path + "/events").text.split("event: result")[0]
    assert not fake.events


def test_cancelled_phone_never_dials(client, monkeypatch, fake):
    model, path, approval = start_phone_run(client, monkeypatch)
    assert client.post(path + "/cancel").json()["status"] == "cancelled"
    assert decide_run(client, path, approval, True).status_code == 409
    assert not fake.events and model.ainvoke.await_count == 1


@pytest.mark.parametrize("sent", [False, True], ids=["setup", "receipt"])
def test_cancel_during_dial_stops_only_unsent_request(client, monkeypatch, fake, sent):
    """설정이나 발신 응답을 기다리는 동안 실행을 취소한다. 실제 통화는 하지 않는다."""
    service = client.app.state.phone
    method = "make_phone_call" if sent else "setup"
    original = getattr(service.client, method)
    entered, release = Event(), Event()

    async def pause(*args):
        result = await original(*args)
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.005)
        return result

    monkeypatch.setattr(service.client, method, pause)
    _, path, pending = start_phone_run(client, monkeypatch)
    try:
        assert decide_run(client, path, pending, True).status_code == 200
        assert entered.wait(timeout=3)
        assert client.post(path + "/cancel").json()["status"] == "cancelled"
    finally:
        release.set()
    client.portal.call(service.drain)
    status = client.get("/phone-calls/" + pending["action"]["operation_id"]).json()
    assert len(fake.dials) == int(sent)
    if sent:
        assert status["status"] == "ACCEPTED" and not status["finished"]
    else:
        assert status["finished"] and "발신하지 않았습니다" in status["error"]


@pytest.mark.parametrize("expired", [False, True])
def test_lost_phone_receipt_requires_fresh_decision_without_redial(
    client, monkeypatch, fake, expired
):
    fake.timeout = True
    model, path, pending = start_phone_run(client, monkeypatch)
    assert decide_run(client, path, pending, True, EDITS).status_code == 200
    retry = wait_run(client, path, "waiting_approval")["approval"]
    assert retry["recovery_reason"] == "unknown_outcome"
    assert retry["action"]["arguments"]["objective"] == EDITS["objective"]
    assert retry["action"]["operation_id"] == pending["action"]["operation_id"]
    assert len(fake.dials) == 1
    assert decide_run(client, path, pending, True).status_code == 409
    if expired:
        # 재확인 화면을 보는 사이 통화 기록까지 만료돼도 같은 작업으로 발신하지 않는다.
        service = client.app.state.phone
        service._discard(service.calls[UUID(pending["action"]["operation_id"])])
    assert decide_run(client, path, retry, True).status_code == 200
    wait_run(client, path, "partial_failed")
    assert phone_result(model)["outcome"] == "unknown" and len(fake.dials) == 1


def test_waiting_runs_do_not_use_capacity(client, monkeypatch, fake):
    for _ in range(runs.MAX_ACTIVE + 1):
        start_phone_run(client, monkeypatch)
    assert not fake.events


@pytest.mark.parametrize("expired", [False, True])
def test_full_capacity_preserves_valid_decisions_and_defers_expiry(
    client, monkeypatch, fake, expired
):
    model, path, approval = start_phone_run(client, monkeypatch)
    blocked = Mock()
    blocked.bind_tools.return_value = blocked

    async def hold(*args, **kwargs):
        await asyncio.Future()

    blocked.ainvoke = hold
    monkeypatch.setattr(runs, "build_model", lambda mode: blocked if mode == "mock" else model)
    body = {"message": "대기", "mode": "mock"}
    busy = []
    for _ in range(8):
        response = client.post("/runs", json=body)
        assert response.status_code == 202
        busy.append(response.json()["run_id"])
    rejected = client.post("/runs", json=body)
    assert rejected.status_code == 429 and rejected.headers["X-Error-Code"] == "AGENT_BUSY"
    for approve in (True, False):
        assert decide_run(client, path, approval, approve).status_code == 429
    assert client.get(path).json()["approval"] == approval
    if expired:
        # 만료 타이머보다 HTTP 요청이 먼저 기한 경과를 발견한 경우
        clock = Mock()
        clock.now.return_value = datetime.fromisoformat(approval["expires_at"])
        monkeypatch.setattr("app.runtime.router.datetime", clock)
        assert decide_run(client, path, approval, True).status_code == 409
        assert client.get(path).json()["approval"]["status"] == "expired"
        assert model.ainvoke.await_count == 1

    assert client.post(f"/runs/{busy[0]}/cancel").json()["status"] == "cancelled"
    if not expired:
        fake.state = "NO_ANSWER"
        assert decide_run(client, path, approval, True).status_code == 200
    assert decide_run(client, path, approval, True).status_code == 409
    wait_run(client, path, "completed" if expired else "partial_failed")
    assert model.ainvoke.await_count == 2
    assert len(fake.dials) == (0 if expired else 1)


@pytest.mark.parametrize(
    ("state", "expected", "maybe_handled"),
    [
        ("COMPLETED", "unknown", False),
        ("IN_PROGRESS", "unknown", False),
        ("NO_ANSWER", "failed", False),
        ("BUSY", "failed", False),
        ("REJECTED", "failed", False),
        ("CANCELED", "unknown", True),
        ("FAILED", "unknown", True),
    ],
)
def test_phone_without_report_is_not_success(
    client, monkeypatch, fake, state, expected, maybe_handled
):
    monkeypatch.setattr("app.runtime.graph.RESULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(phone, "CALL_WAIT_SECONDS", 0.1)
    model, path, approval = start_phone_run(client, monkeypatch)
    fake.state = state
    decide_run(client, path, approval, True)
    run = wait_run(client, path, "partial_failed")
    result = phone_result(model)
    assert result["outcome"] == expected and result["error"]
    assert [row["outcome"] for row in run["result_preview"]["fields"]] == [expected]
    call = client.get("/phone-calls/" + approval["action"]["operation_id"]).json()
    assert call["status"] == state and call["result"] is None
    if maybe_handled:
        assert call["error"] == result["error"]
        assert "처리됐는지는 알 수 없습니다" in call["error"]
    else:
        assert call["error"] is None
    assert model.ainvoke.await_count == 2 and len(fake.dials) == 1


def test_no_result_wait_without_callback(client, monkeypatch, fake, run_logs):
    monkeypatch.setattr(client.app.state.phone.client, "settings", KatSettings("fake"))
    model, path, approval = start_phone_run(client, monkeypatch)
    fake.state = "COMPLETED"
    decide_run(client, path, approval, True).raise_for_status()
    wait_run(client, path, "partial_failed")
    assert phone_result(model)["outcome"] == "unknown"
    assert len(fake.dials) == 1 and not fake.tools
    assert not any(e["stage"] == "phone_result_wait" for e in run_logs())


def test_late_report_survives_capacity_and_restart(client, monkeypatch, fake):
    monkeypatch.setattr("app.runtime.graph.RESULT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(phone, "MAX_CALLS", 2)
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    model, path, approval = start_phone_run(client, monkeypatch)
    fake.state = "COMPLETED"
    decide_run(client, path, approval, True).raise_for_status()
    wait_run(client, path, "partial_failed")
    assert phone_result(model)["outcome"] == "unknown"
    call = "/phone-calls/" + approval["action"]["operation_id"]
    headers, report = sample_report(call)
    rejected = prepare(client)
    client.post(rejected + "/decision", json={"approve": False}).raise_for_status()
    prepare(client)

    service = client.app.state.phone
    client.portal.call(service.restore, service.store)
    assert client.get(rejected).status_code == 404
    assert client.get(call).json()["result"] is None
    assert (
        client.post(
            "/kat/result", json=report, headers=headers | {"X-Zerocall-Call-Id": "other"}
        ).status_code
        == 404
    )
    assert client.post("/kat/result", json=report, headers=headers).status_code == 200
    assert client.get(call).json()["result"] == report
    assert phone_result(model)["outcome"] == "unknown" and model.ainvoke.await_count == 2
    assert len(fake.dials) == 1


def test_capacity_while_only_evictable_call_is_being_removed(fake, monkeypatch):
    async def scenario():
        settings = KatSettings("fake", "https://example.org/kat/result", "z" * 40)
        service = PhoneService(KatClient(settings, httpx.MockTransport(fake)))
        owner = Scope(user_id=uuid4(), assistant_id=uuid4())
        spec = CallSpec(phone_number="01000000000", objective="시험")
        fake.state = "COMPLETED"
        sent = await service.prepare(owner, spec)
        await service.decide(service.owned(owner, sent.id), True)
        rejected = await service.prepare(owner, spec)
        await service.decide(service.owned(owner, rejected.id), False)
        deleting, resume = asyncio.Event(), asyncio.Event()
        delete = service.store.adelete

        async def delayed(store, namespace, key):
            deleting.set()
            await asyncio.wait_for(resume.wait(), 2)
            await delete(namespace, key)

        monkeypatch.setattr(type(service.store), "adelete", delayed)
        first = asyncio.create_task(service.prepare(owner, spec))
        await asyncio.wait_for(deleting.wait(), 2)
        try:
            with pytest.raises(HTTPException, match="429"):
                await service.prepare(owner, spec)
        finally:
            resume.set()
            admitted = await first
        await service.restore(service.store)
        assert service.owned(owner, admitted.id).approval.status == ApprovalStatus.PENDING
        assert (await service.refresh(service.owned(owner, sent.id))).status == "COMPLETED"
        assert len(fake.dials) == 1

    monkeypatch.setattr(phone, "MAX_CALLS", 2)
    asyncio.run(scenario())


def test_evicted_report_is_not_acknowledged_after_delete_reply_is_lost(client, monkeypatch, fake):
    monkeypatch.setattr(phone, "MAX_CALLS", 1)
    fake.state = "COMPLETED"
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True}).raise_for_status()
    headers, report = sample_report(path)
    client.post("/kat/result", json=report, headers=headers).raise_for_status()
    service = client.app.state.phone
    delete = service.store.adelete

    async def lost_reply(store, namespace, key):
        await delete(namespace, key)
        raise TimeoutError

    monkeypatch.setattr(type(service.store), "adelete", lost_reply)
    with pytest.raises(TimeoutError):
        prepare(client)
    assert client.post("/kat/result", json=report, headers=headers).status_code == 404
    assert client.get(path).status_code == 404
    assert len(fake.dials) == 1


@pytest.mark.parametrize("while_waiting", [False, True])
def test_restart_during_call_reports_result_without_redial(monkeypatch, fake, while_waiting):
    """통화 중이나 종료 후 보고를 기다릴 때 재시작해도 원래 결과를 이어받는다."""
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    storage = checkpoint.memory_storage()

    @asynccontextmanager
    async def same():
        yield storage

    monkeypatch.setattr("app.runtime.router.open_storage", same)
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", "z" * 40)

    @contextmanager
    def server():
        app = FastAPI()
        install_playground(app, shared=False)
        app.state.phone.client.transport = httpx.MockTransport(fake)
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as c:
            yield c

    with server() as client:
        model, path, approval = start_phone_run(client, monkeypatch)
    with server() as client:
        assert client.get(path).json()["approval"] == approval
        assert decide_run(client, path, approval, True, EDITS).status_code == 200
        call = wait_call(client, approval)
        if while_waiting:
            fake.state = "COMPLETED"
            wait_for_report(client, path)
    with server() as client:
        assert client.get(path).json()["status"] == "running"
        headers, report = sample_report(call)
        assert client.post("/kat/result", json=report, headers=headers).status_code == 200
        fake.state = "COMPLETED"
        assert wait_run(client, path, "completed")["message"] == "최종 답변"
    assert phone_result(model)["data"]["summary"] == "오후 6시까지"
    assert phone_result(model)["data"]["details"] == approval["action"]["arguments"] | EDITS
    assert fake.dials[0]["inputs"]["objective"] == EDITS["objective"]
    assert len(fake.dials) == 1


@pytest.mark.parametrize("agent_known", [False, True])
def test_restart_before_receipt_never_redials(fake, agent_known):
    """발신 응답을 저장하기 전에 죽으면 다시 걸지 않는다."""

    async def check():
        store = checkpoint.memory_storage().store
        client = KatClient(KatSettings("fake"), httpx.MockTransport(fake))
        before = PhoneService(client)
        await before.restore(store)
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        spec = CallSpec(phone_number="070-0000-0000", objective="안내")
        call = before.owned(scope, (await before.prepare(scope, spec)).id)
        call.decide(ApprovalStatus.CONSUMED)
        call.agent = 3 if agent_known else None
        await before._save(call)

        after = PhoneService(client)
        await after.restore(store)
        result = await after.recover(call.approval.action)
        assert result.outcome == ("unknown" if agent_known else "failed")
        assert not fake.events

    asyncio.run(check())


def test_disabled_and_validation(monkeypatch):
    for k in ("KAT_API_KEY", "KAT_RESULT_URL", "KAT_RESULT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    assert KatSettings.from_env() is None
    for number in ["0507-0000-0000", "1588-0000", "01000000000\n01000000000", "+1", "112"]:
        with pytest.raises(ValueError):
            normalize(number)
    monkeypatch.setenv("KAT_API_KEY", "fake")
    assert KatSettings.from_env() == KatSettings("fake")


@pytest.mark.parametrize(
    ("value", "numbers"),
    [
        ("", set()),
        ("  ", set()),
        ("+82 10-0000-0000", {"01000000000"}),
        ("010-0000-0000, 02-000-0000,01000000000", {"01000000000", "020000000"}),
    ],
)
def test_confirm_numbers_are_empty_by_default_and_normalized(monkeypatch, value, numbers):
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", value)
    settings = KatSettings.from_env()
    assert settings.confirm_numbers == numbers
    assert all(number not in repr(settings) for number in numbers)


@pytest.mark.parametrize("key", ["fake", ""])
@pytest.mark.parametrize("value", ["112", "010-0000-0000,", "01000000000 020000000", "*"])
def test_malformed_confirm_numbers_stop_the_server_without_echoing_them(monkeypatch, key, value):
    monkeypatch.setenv("KAT_API_KEY", key)
    monkeypatch.setenv("HEARTS_KAT_CONFIRM_NUMBERS", value)
    with pytest.raises(ValueError, match="HEARTS_KAT_CONFIRM_NUMBERS") as stopped:
        install_playground(FastAPI(), shared=False)
    assert value not in str(stopped.value) and stopped.value.__cause__ is None


@pytest.mark.parametrize(
    "fields",
    [{}, {"phone_number": ""}, {"phone_number": "0507-0000-0000"}, {"phone_number": "112"}],
)
def test_number_required_no_fallback(client, fake, fields):
    assert client.post("/phone-calls", json={"objective": "문의", **fields}).status_code == 422
    assert not fake.events


@pytest.mark.parametrize(
    ("phone", "normalized"),
    [
        ("02-000-0000", "020000000"),
        ("+82 31-000-0000", "0310000000"),
        ("070-0000-0000", "07000000000"),
    ],
)
def test_destination_is_approved_and_never_replaced(client, fake, phone, normalized):
    path = "/phone-calls"
    spec = {"objective": "문의", "phone_number": phone}
    proposal = client.post(path, json=spec).json()
    assert proposal["destination"] == proposal["details"]["phone_number"] == normalized
    decision = path + "/" + proposal["id"] + "/decision"
    assert (
        client.post(decision, json={"approve": True, "phone_number": "01000000000"}).status_code
        == 422
    )
    assert not fake.events
    assert client.post(decision, json={"approve": True}).status_code == 200
    assert fake.dials[0]["destination"] == normalized
    assert "phone_number" not in fake.dials[0]["inputs"]


def test_existing_agent_changes_stop_dial(client, fake):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True})
    fake.agents[0]["liveModel"] = "unapproved"
    result = client.post(prepare(client) + "/decision", json={"approve": True})
    assert result.json()["status"] == "SETUP_FAILED"
    assert len(fake.dials) == 1


def test_error_payload_is_redacted(client, fake):
    def blocked(req):
        return httpx.Response(403, json={"code": "AO016", "message": "sensitive echo"})

    client.app.state.phone.client.transport = httpx.MockTransport(blocked)
    result = client.post(prepare(client) + "/decision", json={"approve": True})
    assert "AO016" in result.text and "sensitive echo" not in result.text
    assert result.json()["finished"] and not fake.events


def test_restore_does_not_hide_previously_admitted_calls(client, monkeypatch, fake):
    monkeypatch.setattr(phone, "MAX_CALLS", 2)
    fake.state = "COMPLETED"
    call = prepare(client)
    client.post(call + "/decision", json={"approve": True}).raise_for_status()
    rejected = prepare(client)
    client.post(rejected + "/decision", json={"approve": False}).raise_for_status()
    monkeypatch.setattr(phone, "MAX_CALLS", 1)
    service = client.app.state.phone
    client.portal.call(service.restore, service.store)
    response = client.post(
        "/phone-calls",
        json={
            "phone_number": "+82 10-0000-0000",
            "objective": "영업시간 문의",
            "restrictions": "예약 금지",
        },
    )
    assert response.status_code == 429
    assert client.get(rejected).status_code == 200
    headers, report = sample_report(call)
    assert client.post("/kat/result", json=report, headers=headers).status_code == 200
    assert client.get(call).json()["result"] == report
    assert len(fake.dials) == 1


def test_daily_dial_limit_per_user_and_total(fake, monkeypatch):
    """KAT 유료 발신: 사람별, 서버 전체 하루 한도를 넘으면 전화하지 않는다."""
    monkeypatch.setenv("HEARTS_KAT_DAILY_CALLS", "2")
    monkeypatch.setenv("HEARTS_KAT_DAILY_CALLS_TOTAL", "3")

    async def scenario():
        service = PhoneService(KatClient(KatSettings("fake"), httpx.MockTransport(fake)))
        assert (service.daily_per_user, service.daily_total) == (2, 3)
        first, second = (Scope(user_id=uuid4(), assistant_id=uuid4()) for _ in range(2))

        async def call(owner):
            spec = CallSpec(phone_number="01000000000", objective="시험")
            draft = await service.prepare(owner, spec)
            return await service.decide(service.owned(owner, draft.id), True)

        assert not (await call(first)).error
        assert not (await call(first)).error
        assert "발신 한도(2통)" in (await call(first)).error
        assert not (await call(second)).error
        assert "서버 전체 발신 한도(3통)" in (await call(second)).error
        assert len(fake.dials) == 3

        # 통화 기록이 지워지거나 서버가 다시 읽어도 오늘 센 수는 남는다.
        restarted = PhoneService(KatClient(KatSettings("fake"), httpx.MockTransport(fake)))
        await restarted.restore(service.store)
        assert await restarted.count_dial(second)
        assert len(fake.dials) == 3

    asyncio.run(scenario())


def test_daily_dial_limit_defaults(monkeypatch):
    monkeypatch.delenv("HEARTS_KAT_DAILY_CALLS", raising=False)
    monkeypatch.setenv("HEARTS_KAT_DAILY_CALLS_TOTAL", "많이")
    service = PhoneService(Mock())
    assert (service.daily_per_user, service.daily_total) == (20, 100)

    async def scenario():
        for _ in range(5):
            owner = Scope(user_id=uuid4(), assistant_id=uuid4())
            for _ in range(20):
                assert await service.count_dial(owner) is None
        another = Scope(user_id=uuid4(), assistant_id=uuid4())
        assert "서버 전체 발신 한도(100통)" in await service.count_dial(another)

    asyncio.run(scenario())


def test_live_timing_is_forwarded_only_for_the_same_call(client, fake):
    path = prepare(client)
    fake.state = "RINGING"
    first = client.post(path + "/decision", json={"approve": True}).json()
    assert first["connected_at"] is None
    fake.timing = {
        "answeredAt": "2026-12-01T01:02:03Z",
        "answerEstimated": False,
        "timeLimit": 120,
        "aiStartedAt": "2026-12-01T01:02:04Z",
        "terminationRequestedAt": "2026-12-01T01:02:25Z",
    }
    fake.state = "IN_PROGRESS"
    live = client.get(path).json()
    assert live["connected_at"] == fake.timing["answeredAt"]
    assert live["ai_started_at"] == fake.timing["aiStartedAt"]
    assert live["termination_requested_at"] == fake.timing["terminationRequestedAt"]
    assert live["max_seconds"] == 120 and live["connection_estimated"] is False
    assert live["result"] is None and not live["finished"]
    assert "transcript" not in live
    fake.timing["callHistoryId"] = "different-history"
    assert client.get(path).status_code == 502
    assert len(fake.dials) == 1
    del fake.timing["callHistoryId"]
    fake.timing["endedAt"] = "2026-12-01T01:02:30Z"
    fake.state = "COMPLETED"
    assert client.get(path).json()["ended_at"] == fake.timing["endedAt"]


@pytest.mark.parametrize("approve_second", [True, False])
def test_declined_destination_allows_only_a_new_approved_target(
    client, monkeypatch, fake, approve_second
):
    """다른 번호는 별도 승인, 같은 번호는 표기나 목적을 바꿔도 중복이다."""

    def request(number, ident):
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "make_phone_call",
                    "id": ident,
                    "args": {"phone_number": number, "objective": f"빈자리 확인 {ident}"},
                }
            ],
        )

    model = Mock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(
        side_effect=[
            request("02-000-0000", "a"),
            request("020000000", "duplicate"),
            request("02-000-0001", "b"),
            AIMessage(content="확인 결과입니다."),
        ]
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(phone, "POLL_SECONDS", 0.02)
    body = {"message": "첫 식당이 거절하면 두 번째 식당에도 빈자리를 물어봐. 전화마다 승인받아."}
    path = "/runs/" + client.post("/runs", json=body).json()["run_id"]
    first = wait_run(client, path, "waiting_approval")["approval"]
    decide_run(client, path, first, True).raise_for_status()
    headers, report = sample_report(wait_call(client, first))
    report.update(outcome="DECLINED", summary="빈자리 없음")
    client.post("/kat/result", json=report, headers=headers).raise_for_status()
    fake.state = "COMPLETED"
    second = wait_run(client, path, "waiting_approval")["approval"]
    assert len(fake.dials) == 1
    assert first["approval_id"] != second["approval_id"]
    assert first["action"]["operation_id"] != second["action"]["operation_id"]
    assert second["action"]["arguments"]["phone_number"] == "020000001"
    assert "이미 처리한" in model.ainvoke.await_args_list[2].args[0][-1].text
    assert decide_run(client, path, first, True).status_code == 409
    fake.request_id = str(uuid4())
    fake.state = "ACCEPTED"
    decide_run(client, path, second, approve_second).raise_for_status()
    if approve_second:
        headers, report = sample_report(wait_call(client, second))
        client.post("/kat/result", json=report, headers=headers).raise_for_status()
        fake.state = "COMPLETED"
    view = wait_run(client, path, "completed" if approve_second else "partial_failed")
    assert len(fake.dials) == (2 if approve_second else 1)
    outcomes = [field["outcome"] for field in view["result_preview"]["fields"]]
    assert outcomes == (["failed", "succeeded"] if approve_second else ["failed"])


def wait_for_report(client, path):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        view = client.get(path).json()
        if "처리 결과" in (view.get("progress_preview") or {}).get("title", ""):
            return view
        time.sleep(0.01)
    pytest.fail("보고 대기 상태에 진입하지 않았습니다.")


def test_late_phone_report_resumes_original_task(client, monkeypatch, fake, run_logs):
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    model, path, call, (headers, report) = approved_run(client, monkeypatch)
    fake.state = "COMPLETED"
    view = wait_for_report(client, path)
    assert view["status"] == "running" and model.ainvoke.await_count == 1
    for _ in range(2):
        client.post("/kat/result", json=report, headers=headers).raise_for_status()
    view = wait_run(client, path, "completed")
    assert phone_result(model)["outcome"] == "succeeded"
    assert model.ainvoke.await_count == 2 and len(fake.dials) == 1
    assert [row["outcome"] for row in view["result_preview"]["fields"]] == ["succeeded"]
    records = [e for e in run_logs() if e["run_id"] == view["run_id"]]
    begin, end = [e for e in records if e["stage"] == "phone_result_wait"]
    assert (begin["status"], end["status"]) == ("started", "completed")
    assert begin["call_id"] == end["call_id"]
    assert end["duration_ms"] >= 0
    tools = [e for e in records if e["stage"] == "tool" and e.get("tool_name") == "make_phone_call"]
    assert tools[1]["sequence"] < begin["sequence"] < end["sequence"] < tools[2]["sequence"]
