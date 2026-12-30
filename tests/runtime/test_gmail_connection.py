"""앱의 Gmail 연결, 상태, 끊기. 실제 라우터와 인증을 거치고 Google과 KMS는 대역이다."""

from urllib.parse import parse_qs

import httpx
import pytest
import sqlalchemy as sa

from app.integration import gmail_connection
from app.integration.connections import ConnectionStore, TokenCipher, connections
from app.integration.oauth import GMAIL_METADATA
from tests.integration.test_connections import FakeKms, error

from .api_helpers import issue, shared_client

PATH = gmail_connection.PATH
WEB, IOS = "web.apps.example", "ios.apps.example"
VERIFIER = "v" * 43


class FakeGoogle:
    """코드는 한 번만 쓸 수 있고, 철회한 토큰은 갱신되지 않는다."""

    def __init__(self):
        self.scope = GMAIL_METADATA
        self.codes = {f"code-{n}" for n in range(5)}
        self.valid = set()
        self.requests = []
        self.down = False

    def __call__(self, request):
        if self.down:
            raise httpx.ConnectError("made-up-secret")
        form = {k: v[0] for k, v in parse_qs(request.content.decode(), True).items()}
        self.requests.append(form)
        if request.url.path == "/revoke":
            known = form["token"] in self.valid
            self.valid.discard(form["token"])
            return httpx.Response(200 if known else 400, json={})
        if form["grant_type"] == "refresh_token":
            if form["refresh_token"] not in self.valid:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "fake-access", "expires_in": 3600})
        if form["code"] not in self.codes:
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.codes.remove(form["code"])
        token = "fake-refresh-" + form["code"]
        self.valid.add(token)
        return httpx.Response(
            200, json={"access_token": "a", "refresh_token": token, "scope": self.scope}
        )

    def refreshes(self):
        return sum(r.get("grant_type") == "refresh_token" for r in self.requests)


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def kms():
    return FakeKms()


@pytest.fixture
def clock():
    return [0.0]


@pytest.fixture
def client(proxy, engine, monkeypatch, google, kms, clock):
    service = gmail_connection.GmailConnections(
        ConnectionStore(engine, TokenCipher(kms, "fake-key")),
        gmail_connection._client(WEB, "fake-client-secret"),
        gmail_connection._client(IOS),
        httpx.Client(transport=httpx.MockTransport(google)),
        now=lambda: clock[0],
    )
    monkeypatch.setattr(gmail_connection, "from_env", lambda: service)
    with shared_client(proxy) as client:
        yield client


@pytest.fixture
def me(client):
    return {"X-API-Key": issue(client)["api_key"]}


def status(client, headers):
    reply = client.get(PATH, headers=headers)
    assert reply.status_code == 200, reply.text
    return reply.json()["status"]


def rows(engine):
    with engine.connect() as conn:
        return conn.scalar(sa.select(sa.func.count()).select_from(connections))


def test_android_connects_checks_and_disconnects(client, me, google, engine):
    assert status(client, me) == "not_connected"
    reply = client.put(PATH, json={"code": "code-1"}, headers=me)
    assert reply.json() == {"status": "connected"}
    assert "fake-refresh" not in reply.text
    sent = google.requests[0]
    assert (sent["client_id"], sent["client_secret"]) == (WEB, "fake-client-secret")
    assert sent["redirect_uri"] == ""
    assert status(client, me) == "connected"

    assert client.delete(PATH, headers=me).json() == {
        "status": "not_connected",
        "google_access_revoked": True,
    }
    assert google.valid == set() and rows(engine) == 0
    assert status(client, me) == "not_connected"
    # 응답을 잃은 앱이 다시 보내도 같은 결과다.
    assert client.delete(PATH, headers=me).json()["google_access_revoked"]


def test_ios_uses_its_own_client_without_a_secret(client, me, google):
    body = {"code": "code-1", "code_verifier": VERIFIER}
    assert client.put(PATH, json=body, headers=me).status_code == 200
    assert status(client, me) == "connected"
    exchange, refresh = google.requests
    assert exchange["code_verifier"] == VERIFIER
    assert exchange["redirect_uri"] == "example.apps.ios:/oauth2redirect"
    for sent in (exchange, refresh):
        assert sent["client_id"] == IOS and "client_secret" not in sent


def test_readonly_alone_permits_connection(client, me, google):
    google.scope = "openid https://www.googleapis.com/auth/gmail.readonly"
    assert client.put(PATH, json={"code": "code-1"}, headers=me).status_code == 200
    assert status(client, me) == "connected"


def test_connection_belongs_to_the_key_owner(client, me):
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    client.put(PATH, json={"code": "code-1"}, headers=me)
    assert status(client, other) == "not_connected"
    client.delete(PATH, headers=other)
    assert status(client, me) == "connected"
    assert client.get(PATH).status_code == 401


def test_revoked_grant_asks_to_reconnect_without_asking_google_again(client, me, google):
    client.put(PATH, json={"code": "code-1"}, headers=me)
    google.valid.clear()
    assert [status(client, me) for _ in range(3)] == ["reconnect_required"] * 3
    assert google.refreshes() == 1
    client.put(PATH, json={"code": "code-2"}, headers=me)
    assert status(client, me) == "connected"


def test_access_token_is_reused_until_it_expires(client, me, google, clock):
    client.put(PATH, json={"code": "code-1"}, headers=me)
    assert [status(client, me) for _ in range(3)] == ["connected"] * 3
    assert google.refreshes() == 1
    clock[0] = 3600
    assert status(client, me) == "connected"
    assert google.refreshes() == 2


@pytest.mark.parametrize("broken", ["google", "kms"])
def test_outage_is_not_reported_as_a_lost_connection(client, me, google, kms, broken):
    client.put(PATH, json={"code": "code-1"}, headers=me)
    google.down = broken == "google"
    kms.failure = error("ThrottlingException") if broken == "kms" else None
    reply = client.get(PATH, headers=me)
    assert reply.status_code == 503 and "made-up-secret" not in reply.text
    google.down, kms.failure = False, None
    assert status(client, me) == "connected"


@pytest.mark.parametrize("broken", ["google", "kms"])
def test_disconnecting_during_an_outage_still_deletes_our_copy(
    client, me, google, kms, engine, broken
):
    client.put(PATH, json={"code": "code-1"}, headers=me)
    google.down = broken == "google"
    kms.failure = error("ThrottlingException") if broken == "kms" else None
    assert client.delete(PATH, headers=me).json()["google_access_revoked"] is False
    assert rows(engine) == 0


def test_refused_requests_store_nothing(client, me, google, engine):
    assert client.put(PATH, json={"code": "used-code"}, headers=me).status_code == 400
    google.scope = "openid"
    assert client.put(PATH, json={"code": "code-1"}, headers=me).status_code == 403
    bad = client.put(PATH, json={"code": "secret-code", "code_verifier": "short"}, headers=me)
    assert bad.status_code == 422 and "secret-code" not in bad.text
    assert rows(engine) == 0


def test_server_without_settings(proxy, engine):
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client)["api_key"]}
        assert status(client, me) == "unavailable"
        assert client.put(PATH, json={"code": "code-1"}, headers=me).status_code == 503


def test_half_configured_settings_fail_at_start(monkeypatch):
    monkeypatch.setenv("HEARTS_GMAIL_KMS_KEY", "fake-key")
    with pytest.raises(RuntimeError):
        gmail_connection.from_env()
