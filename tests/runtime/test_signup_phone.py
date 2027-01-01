"""일반 전화는 모든 계정에 같은 발신 규칙을 적용한다. 실제 KAT와 로그인 서비스에 접속하지 않는다."""

from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import Action
from app.core.developer_keys import issue
from app.interaction import ai_consent
from app.playground import scope_for
from tests.interaction.test_phone import FakeKat

from .api_helpers import HOST, create_app, login

LISTED, OTHER = "01000000001", "01000000000"
SIGNUPS = ("google:a", "apple:a", "kakao:a")
CALLS = "/api/phone-calls"


@pytest.fixture
def fake():
    return FakeKat()


@pytest.fixture
def client(proxy, engine, monkeypatch, fake):
    # 이 시험은 동의한 사용자에게 발신 규칙이 동일하게 적용되는지 검사한다.
    async def accepted(store, scope):
        return ai_consent.Consent(agreed=True, revision=1)

    monkeypatch.setattr(ai_consent, "state", accepted)
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.delenv("KAT_RESULT_URL", raising=False)
    monkeypatch.delenv("KAT_RESULT_SECRET", raising=False)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", LISTED)
    app = create_app()
    app.state.phone.client.transport = httpx.MockTransport(fake)
    with TestClient(app, base_url=f"https://{HOST}", headers=proxy) as client:
        yield client


def draft(client, engine, owner, number):
    headers = {"X-API-Key": issue(engine, owner).api_key}
    body = {"phone_number": number, "objective": "영업시간 문의"}
    return headers, client.post(CALLS, headers=headers, json=body)


def approve(client, headers, response):
    url = f"{CALLS}/{response.json()['id']}/decision"
    return client.post(url, headers=headers, json={"approve": True}).raise_for_status().json()


@pytest.mark.parametrize("owner", [*SIGNUPS, "dev2"])
@pytest.mark.parametrize("listed", [LISTED, "", None])
def test_unlisted_call_requires_only_approval(client, engine, monkeypatch, fake, owner, listed):
    if listed is None:
        monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS")
    else:
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", listed)
    headers, response = draft(client, engine, owner, OTHER)
    assert response.status_code == 201
    assert not fake.events
    assert not approve(client, headers, response)["error"]
    assert [dial["destination"] for dial in fake.dials] == [OTHER]


def test_booking_list_change_does_not_block_an_approved_call(client, engine, monkeypatch, fake):
    headers, response = draft(client, engine, "google:a", LISTED)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "")
    assert not approve(client, headers, response)["error"]
    assert [dial["destination"] for dial in fake.dials] == [LISTED]


@pytest.mark.parametrize("kind", ["api", "session"])
@pytest.mark.parametrize("owner", [*SIGNUPS, "dev2"])
def test_agent_call_uses_the_same_rule(client, engine, fake, kind, owner):
    issue(engine, owner)
    action = Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=scope_for(kind, owner),
        tool_name="make_phone_call",
        arguments={
            "phone_number": OTHER,
            "objective": "영업시간 문의",
            "conditions": "",
            "restrictions": "",
        },
    )
    fake.state = "COMPLETED"
    result = client.portal.call(client.app.state.phone.call_approved, action)
    assert result.execution_confirmed
    assert [dial["destination"] for dial in fake.dials] == [OTHER]


def test_api_and_web_share_twenty_calls(client, engine, fake):
    owner = "apple:a"
    key = issue(engine, owner).api_key
    login(client, {"api_key": key})
    service = client.app.state.phone
    for _ in range(19):
        assert client.portal.call(service.count_dial, scope_for("api", owner)) is None

    body = {"phone_number": OTHER, "objective": "영업시간 문의"}
    headers = {"Origin": f"https://{HOST}"}
    draft_id = (
        client.post("/phone-calls", headers=headers, json=body).raise_for_status().json()["id"]
    )
    response = client.post(
        f"/phone-calls/{draft_id}/decision", headers=headers, json={"approve": True}
    )
    assert not response.raise_for_status().json()["error"]
    headers = {"X-API-Key": key}
    response = client.post(CALLS, headers=headers, json=body)
    assert "발신 한도(20통)" in approve(client, headers, response)["error"]
    assert len(fake.dials) == 1
