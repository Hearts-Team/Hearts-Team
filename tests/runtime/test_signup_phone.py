"""공개 가입한 계정은 서버에 등록한 번호로만 전화한다. 실제 KAT와 로그인 서비스에 접속하지 않는다."""

from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import Action, ToolOutcome
from app.core.developer_keys import issue
from app.interaction.phone import SIGNUP_REFUSED
from app.playground import scope_for
from tests.interaction.test_phone import FakeKat

from .api_helpers import HOST, create_app

LISTED, OTHER = "01000000001", "01000000000"
SIGNUPS = ("google:a", "apple:a", "kakao:a")
CALLS = "/api/phone-calls"


@pytest.fixture
def fake():
    return FakeKat()


@pytest.fixture
def client(proxy, engine, monkeypatch, fake):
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


@pytest.mark.parametrize("owner", SIGNUPS)
@pytest.mark.parametrize("listed", [LISTED, "", None])
def test_signup_cannot_draft_a_call_to_an_unlisted_number(
    client, engine, monkeypatch, fake, owner, listed
):
    if listed is None:
        monkeypatch.delenv("HEARTS_BOOKING_INQUIRY_NUMBERS")
    else:
        monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", listed)
    _, response = draft(client, engine, owner, OTHER)
    assert response.status_code == 403
    assert response.json()["detail"] == SIGNUP_REFUSED
    assert not fake.events


@pytest.mark.parametrize(("owner", "number"), [("google:a", LISTED), ("dev2", OTHER)])
def test_listed_numbers_and_teammates_still_call(client, engine, fake, owner, number):
    headers, response = draft(client, engine, owner, number)
    assert response.status_code == 201
    assert not approve(client, headers, response)["error"]
    assert [dial["destination"] for dial in fake.dials] == [number]


def test_number_removed_after_the_draft_is_not_called(client, engine, monkeypatch, fake):
    headers, response = draft(client, engine, "google:a", LISTED)
    monkeypatch.setenv("HEARTS_BOOKING_INQUIRY_NUMBERS", "")
    assert approve(client, headers, response)["error"] == SIGNUP_REFUSED
    assert not fake.events


@pytest.mark.parametrize("kind", ["api", "session"])
@pytest.mark.parametrize("owner", SIGNUPS)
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
    result = client.portal.call(client.app.state.phone.call_approved, action)
    assert result.outcome == ToolOutcome.FAILED and SIGNUP_REFUSED in result.error
    assert not fake.events


def test_unknown_account_type_blocks_the_call(client, engine, fake):
    def broken(scope):
        raise ConnectionError

    headers, response = draft(client, engine, "dev2", OTHER)
    client.app.state.phone.is_signup = broken
    assert "확인하지 못해" in approve(client, headers, response)["error"]
    assert not fake.events
