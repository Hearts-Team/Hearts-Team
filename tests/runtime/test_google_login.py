"""앱의 Google 로그인: ID 토큰을 확인해 기존 팀원과 새 Google 계정에 개인 API 키를 준다.

실제 Google에 접속하지 않는다. 테스트용 RSA 키로 서명한 가상 ID 토큰을 쓴다.
"""

import time
from datetime import UTC

import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.developer_keys import MAX_ACTIVE_KEYS, IssuedKey, keys
from app.integration import google_login, login_email

from .api_helpers import HOST, shared_client

APP = "ios.apps.googleusercontent.com"
WEB = "web.apps.googleusercontent.com"
PATH = google_login.PATH
SIGNER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def id_token(signer=SIGNER, **claims):
    now = int(time.time())
    body = {
        "iss": "https://accounts.google.com",
        "aud": APP,
        "sub": "1001",
        "email": "Teammate@Example.com",
        "email_verified": True,
        "iat": now,
        "exp": now + 600,
    } | claims
    return jwt.encode(body, signer, algorithm="RS256")


@pytest.fixture(autouse=True)
def clean_login_settings(monkeypatch):
    for name in ("HEARTS_GOOGLE_SIGNUP", "HEARTS_GOOGLE_CLIENT_IDS", "HEARTS_GOOGLE_LOGIN_ALLOW"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def signup(monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_SIGNUP", "1")


@pytest.fixture
def client(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", f"{APP},{WEB}")
    monkeypatch.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", "teammate@example.com=dev2")
    monkeypatch.setattr(
        google_login, "google_signing_key", lambda: lambda token: SIGNER.public_key()
    )
    with shared_client(proxy) as client:
        yield client


def login(client, token):
    return client.post(PATH, json={"id_token": token})


def test_allowed_teammate_gets_a_working_key(client):
    response = login(client, id_token())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    key = response.json()
    assert key["developer"] == "dev2"
    assert client.get("/api/config", headers={"X-API-Key": key["api_key"]}).status_code == 200


@pytest.mark.parametrize(
    ("token", "status"),
    [
        (id_token(aud="another-app"), 401),
        (id_token(iss="https://evil.example"), 401),
        (id_token(exp=int(time.time()) - 3600), 401),
        (id_token(signer=OTHER), 401),
        ("not-a-token", 401),
        (id_token(email="stranger@example.com"), 403),
        (id_token(email_verified=False), 403),
    ],
)
def test_rejections_issue_no_key(client, engine, token, status):
    response = login(client, token)
    assert response.status_code == status
    assert "api_key" not in response.text
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(keys)) == 0


def test_repeated_login_replaces_oldest_key_at_limit(client, engine):
    issued = [login(client, id_token()).json() for _ in range(MAX_ACTIVE_KEYS + 1)]
    first, last = issued[0]["api_key"], issued[-1]["api_key"]
    assert client.get("/api/config", headers={"X-API-Key": first}).status_code == 401
    assert client.get("/api/config", headers={"X-API-Key": last}).status_code == 200


def test_closed_without_settings(proxy, engine):
    with shared_client(proxy) as client:
        assert login(client, id_token()).status_code == 401


def test_half_configured_settings_fail_at_start(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
    with pytest.raises(RuntimeError):
        shared_client(proxy).__enter__()


@pytest.mark.usefixtures("signup")
def test_signup_preserves_team_and_separates_google_accounts(client):
    def account(**claims):
        response = login(client, id_token(**claims))
        assert response.status_code == 200
        key = response.json()
        config = client.get("/api/config", headers={"X-API-Key": key["api_key"]})
        return key["developer"], config.raise_for_status().json()["user_id"]

    team = account()
    user = account(sub="new-subject", email="new@example.com")
    again = account(
        sub="new-subject", email="changed@example.com", aud=WEB, iss="accounts.google.com"
    )
    other = account(sub="other-subject", email="new@example.com")
    assert team[0] == "dev2"
    assert user == again
    assert len({team[1], user[1], other[1]}) == 3
    assert "new-subject" not in user[0] and "new@example.com" not in user[0]


@pytest.mark.usefixtures("signup")
def test_public_key_cannot_read_team_reports(client):
    item = login(client, id_token(sub="public", email="new@example.com")).raise_for_status().json()
    headers = {"X-API-Key": item["api_key"]}
    assert client.get("/api/runs/metrics", headers=headers).status_code == 403
    assert (
        client.post("/login", headers={**headers, "Origin": f"https://{HOST}"}).status_code == 204
    )
    assert client.get("/runs/metrics").status_code == 403
    assert client.get("/runs/usage/team").status_code == 403


@pytest.mark.usefixtures("signup")
def test_signup_without_team_mapping(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
    monkeypatch.setattr(
        google_login, "google_signing_key", lambda: lambda token: SIGNER.public_key()
    )
    with shared_client(proxy) as client:
        assert login(client, id_token()).status_code == 200


@pytest.mark.parametrize(
    ("claims", "status"),
    [
        ({"sub": ""}, 401),
        ({"sub": " "}, 401),
        ({"sub": None}, 401),
        ({"email": ""}, 403),
        ({"email": None}, 403),
        ({"email_verified": False}, 403),
        ({"aud": "another-app"}, 401),
        ({"iss": "https://other.example"}, 401),
        ({"signer": OTHER}, 401),
    ],
)
@pytest.mark.usefixtures("signup")
def test_invalid_signup_issues_no_key(client, engine, claims, status):
    assert login(client, id_token(**claims)).status_code == status
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(keys)) == 0


def test_public_signup_requires_explicit_mode_and_client(monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_SIGNUP", "1")
    with pytest.raises(RuntimeError):
        google_login.GoogleLogin.from_env()
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
    monkeypatch.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", "member@example.com=google:reserved")
    with pytest.raises(RuntimeError):
        google_login.GoogleLogin.from_env()
    monkeypatch.setenv("HEARTS_GOOGLE_LOGIN_ALLOW", "member@example.com=dev2")
    monkeypatch.setenv("HEARTS_GOOGLE_SIGNUP", "typo")
    with pytest.raises(RuntimeError):
        google_login.GoogleLogin.from_env()


@pytest.mark.runtime_db
@pytest.mark.usefixtures("signup", "reopen")
def test_verified_login_address_is_scoped_and_expires(client, engine):
    storage = client.app_state["storage"]

    def accounts(*owners):
        return client.portal.call(login_email.load_emails, storage, owners)

    def sign(address, subject):
        response = login(client, id_token(email=address, sub=subject)).raise_for_status()
        assert address not in response.text
        return IssuedKey.model_validate(response.json())

    team = sign("teammate@example.com", "team").developer
    first = sign("first@example.invalid", "dashboard")
    latest = sign("latest@example.invalid", "dashboard")
    owner = first.developer
    assert owner == latest.developer and owner != team
    assert accounts(team) == {team: "teammate@example.com"}
    client.portal.call(login_email.remember_email, storage, engine, first, "first@example.invalid")
    assert accounts(owner, team) == {
        team: "teammate@example.com",
        owner: "latest@example.invalid",
    }

    async def expiry(*, expire=False):
        async with storage.store.conn.connection() as conn:
            params = (login_email.PREFIX, login_email._key(owner))
            if expire:
                await conn.execute(
                    "UPDATE runtime.store SET expires_at=now()-interval '1 second' "
                    "WHERE prefix=%s AND key=%s",
                    params,
                )
            result = await conn.execute(
                "SELECT expires_at FROM runtime.store WHERE prefix=%s AND key=%s", params
            )
            row = await result.fetchone()
            return row["expires_at"] if row else None

    assert client.portal.call(expiry) == latest.expires_at.replace(tzinfo=UTC)
    client.portal.call(lambda: expiry(expire=True))
    assert accounts(owner) == {}
    client.portal.call(storage.store.sweep_ttl)
    assert client.portal.call(expiry) is None
