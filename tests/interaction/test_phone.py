"""외부 전화망, 개인 번호, 실제 키 없이 발신 및 취소를 확인한다."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app.contracts import Scope
from app.integration.connectors.kat import CallSpec, KatClient, KatSettings, normalize
from app.interaction import phone
from app.interaction.computer_use import agent
from app.interaction.phone import PhoneService
from app.playground import install_playground
from app.runtime import runs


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


def test_setup_once_and_end(client, fake):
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


def test_bad_edits_leave_draft_pending(client, fake):
    path = prepare(client)
    original = client.get(path).json()["details"]
    for body in [
        {"approve": False, "details": original},
        {"approve": True, "details": {**original, "phone_number": "0200000000"}},
        {"approve": True, "details": {**original, "objective": " "}},
        {"approve": True, "details": {**original, "restrictions": "가" * 601}},
        {"approve": True, "details": {**original, "extra": "invalid"}},
        {
            "approve": True,
            "details": {"phone_number": original["phone_number"], "objective": "문의"},
        },
    ]:
        assert client.post(path + "/decision", json=body).status_code == 422
    draft = client.get(path).json()
    assert draft["approval"] == "pending" and draft["details"] == original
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
        draft = service.prepare(scope, CallSpec(phone_number="070-0000-0000", objective="안내"))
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
            "name": "prepare_phone_call",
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
    assert waiting["phone_call"]["status"] == "PENDING"
    assert model.ainvoke.await_count == 1
    return model, path, "/phone-calls/" + waiting["phone_call"]["id"]


@pytest.mark.parametrize("mixed", [False, True])
def test_phone_resumes_into_browser(client, monkeypatch, fake, mixed):
    browse = AsyncMock(return_value="공개 웹 결과")
    monkeypatch.setattr(agent, "browse", browse)
    model, path, call = start_phone_run(client, monkeypatch, browser=True, mixed=mixed)
    assert not fake.events
    browse.assert_not_awaited()
    details = {
        "phone_number": "020000000",
        "objective": "세 명 예약 문의",
        "conditions": "오후 8시",
        "restrictions": "선결제 금지",
    }
    body = {"approve": True, "details": details}
    decision = client.post(call + "/decision", json=body)
    assert decision.status_code == 200
    assert decision.json()["details"] == details
    assert client.post(call + "/decision", json={"approve": True}).status_code == 409
    inputs = fake.dials[0]["inputs"]
    assert inputs["operationId"] == call.split("/")[-1]
    for key in ("objective", "conditions", "restrictions"):
        assert inputs[key] == details[key]
    headers, report = sample_report(call)
    for _ in range(2):
        assert client.post("/kat/result", json=report, headers=headers).status_code == 200
    assert client.get(path).json()["status"] == "running"
    assert model.ainvoke.await_count == 1
    browse.assert_not_awaited()
    # 클라이언트가 전화 상태를 폴링하지 않아도 서버가 종료를 확인한다.
    fake.state = "COMPLETED"
    view = wait_run(client, path, "completed")
    assert view["phone_call"]["result"] == report
    assert view["message"] == "최종 답변"
    assert view["summary"]["tool_calls"] == 2
    assert view["summary"]["model_calls"] == 3
    assert len(fake.dials) == 1
    browse.assert_awaited_once()
    messages = model.ainvoke.await_args_list[1].args[0]
    response = next(m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "call1")
    assert json.loads(response.content) == {
        "status": "COMPLETED",
        "outcome": "ANSWERED",
        "summary": "오후 6시까지",
        "details": details,
    }
    assert model.ainvoke.await_args.args[0][-1].text == "공개 웹 결과"
    stream = client.get(path + "/events").text
    assert stream.count("event: phone_approval") == stream.count("event: result") == 1
    assert stream.index("event: phone_approval") < stream.index("browser_use")
    assert "020000000" not in stream.split("event: result")[0]


@pytest.mark.parametrize("action", ["reject", "cancel", "expire"])
def test_waiting_phone_stops_without_dial(client, monkeypatch, fake, action):
    model, path, call = start_phone_run(client, monkeypatch)
    if action == "cancel":
        client.post(path + "/cancel")
    elif action == "expire":
        pending = client.app.state.phone.calls[UUID(call.split("/")[-1])]
        pending.approval = pending.approval.model_copy(update={"expires_at": datetime.now(UTC)})
        client.get(call)
    else:
        client.post(call + "/decision", json={"approve": False})
    wait_run(client, path, "cancelled")
    assert client.post(call + "/decision", json={"approve": True}).status_code == 409
    assert not fake.events and model.ainvoke.await_count == 1


@pytest.mark.parametrize(
    ("state", "expected"), [("COMPLETED", "COMPLETED"), ("IN_PROGRESS", "TIMEOUT")]
)
def test_phone_no_report_is_unknown(client, monkeypatch, fake, state, expected):
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(phone, "CALL_WAIT_SECONDS", 0.1)
    model, path, call = start_phone_run(client, monkeypatch)
    fake.state = state
    client.post(call + "/decision", json={"approve": True})
    wait_run(client, path, "completed")
    result = json.loads(model.ainvoke.await_args.args[0][-1].text)
    assert result == {
        "status": expected,
        "outcome": "UNKNOWN",
        "summary": None,
        "details": client.get(call).json()["details"],
    }
    assert len(fake.dials) == 1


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
