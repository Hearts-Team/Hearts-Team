"""외부 전화망, 개인 번호, 실제 키 없이 발신 및 취소를 확인한다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.contracts import Scope
from app.integration.connectors.kat import CallSpec, KatClient, KatSettings, normalize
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


def test_report_auth_and_replay(client, fake):
    path = prepare(client)
    client.post(path + "/decision", json={"approve": True})
    headers = {
        "Authorization": "Bearer " + "z" * 40,
        "X-Zerocall-Agent-Id": "3",
        "X-Zerocall-Call-Id": "history",
        "Idempotency-Key": "example",
    }
    body = {"operationId": path.split("/")[-1], "outcome": "ANSWERED", "summary": "오후 6시까지"}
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


def test_model_can_only_propose(client, monkeypatch, fake):
    model = Mock()
    model.bind_tools.return_value = model
    model.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "prepare_phone_call",
                        "args": {"phone_number": "02-000-0000", "objective": "예약 문의"},
                        "id": "call1",
                    }
                ],
            ),
            AIMessage(content="제안했습니다."),
        ]
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run_id = client.post("/runs", json={"message": "예약 전화 부탁해"}).json()["run_id"]
    assert "event: result" in client.get(f"/runs/{run_id}/events").text
    result = client.get(f"/runs/{run_id}").json()
    assert result["phone_call"]["destination"] == "020000000"
    assert result["phone_call"]["status"] == "PENDING"
    assert result["phone_call"]["details"]["objective"] == "예약 문의"
    assert fake.events == []


def test_disabled_and_validation(monkeypatch):
    for k in ("KAT_API_KEY", "KAT_RESULT_URL", "KAT_RESULT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    assert KatSettings.from_env() is None
    for phone in ["0507-0000-0000", "1588-0000", "01000000000\n01000000000", "+1", "112"]:
        with pytest.raises(ValueError):
            normalize(phone)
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
