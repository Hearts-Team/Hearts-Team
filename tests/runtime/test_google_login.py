"""앱의 Google 로그인: ID 토큰을 확인해 허용 목록의 팀원에게만 개인 API 키를 준다.

실제 Google에 접속하지 않는다. 테스트용 RSA 키로 서명한 가상 ID 토큰을 쓴다.
"""

import time

import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.developer_keys import MAX_ACTIVE_KEYS, keys
from app.integration import google_login

from .api_helpers import shared_client

APP = "ios.apps.googleusercontent.com"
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


@pytest.fixture
def client(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_GOOGLE_CLIENT_IDS", APP)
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
