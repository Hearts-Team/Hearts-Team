"""실제 계정 없이 서명, 계정 분리, 난수 소비 및 팀 권한을 확인한다."""

import time
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.integration import login_email, social_login

from .api_helpers import shared_client

SIGNER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def client(proxy, engine, monkeypatch):
    for provider in social_login.PROVIDERS:
        monkeypatch.setenv(f"HEARTS_{provider.name.upper()}_CLIENT_ID", f"test-{provider.name}")
    monkeypatch.setattr(social_login, "signing_key", lambda provider: lambda t: SIGNER.public_key())
    with shared_client(proxy) as client:
        yield client


def token(provider, nonce, signer=SIGNER, **kwargs):
    now = int(time.time())
    claims = {
        "iss": provider.issuer,
        "aud": f"test-{provider.name}",
        "sub": "synthetic-subject",
        "nonce": nonce,
        "iat": now,
        "exp": now + 120,
    } | kwargs
    return jwt.encode(claims, signer, algorithm="RS256", headers={"kid": "test-key"})


def sign_in(client, provider, **kwargs):
    path = f"/api/auth/{provider.name}"
    challenge = client.post(path + "/nonce")
    assert challenge.headers["cache-control"] == "no-store"
    body = {"id_token": token(provider, challenge.json()["nonce"], **kwargs)}
    result = client.post(path, json=body)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert client.post(path, json=body).status_code == 401
    return result.json()


@pytest.mark.parametrize("provider", social_login.PROVIDERS)
def test_private_account_and_replay(client, provider):
    first = sign_in(client, provider)
    assert first["developer"].startswith(provider.name + ":")
    assert "synthetic-subject" not in first["developer"]
    assert sign_in(client, provider)["developer"] == first["developer"]
    assert sign_in(client, provider, sub="another")["developer"] != first["developer"]
    headers = {"X-API-Key": first["api_key"]}
    assert client.get("/api/config", headers=headers).status_code == 200
    assert client.get("/api/runs/metrics", headers=headers).status_code == 403


def test_providers_are_independent(client):
    apple = sign_in(client, social_login.APPLE)
    kakao = sign_in(client, social_login.KAKAO)
    assert apple["developer"] != kakao["developer"]
    nonce = client.post("/api/auth/apple/nonce").json()["nonce"]
    body = {"id_token": token(social_login.KAKAO, nonce)}
    assert client.post("/api/auth/kakao", json=body).status_code == 401


@pytest.mark.parametrize("provider", social_login.PROVIDERS)
def test_invalid_does_not_consume_challenge_or_expose_input(client, provider):
    path = f"/api/auth/{provider.name}"
    nonce = client.post(path + "/nonce").json()["nonce"]
    for changes in ({"iss": "wrong"}, {"aud": "wrong"}, {"signer": OTHER}, {"exp": 1}, {"sub": ""}):
        result = client.post(path, json={"id_token": token(provider, nonce, **changes)})
        assert result.status_code == 401 and "api_key" not in result.text
    bad = client.post(path, json={"id_token": ["private-placeholder"]})
    assert bad.status_code == 422 and "private-placeholder" not in bad.text
    assert client.post(path, json={"id_token": token(provider, nonce)}).status_code == 200


def test_expired_nonce(client, monkeypatch):
    path = "/api/auth/apple"
    nonce = client.post(path + "/nonce").json()["nonce"]
    clock = time.monotonic() + 301
    monkeypatch.setattr(social_login, "time", type("Clock", (), {"monotonic": lambda: clock}))
    assert client.post(path, json={"id_token": token(social_login.APPLE, nonce)}).status_code == 401


def test_no_routes_without_configuration(proxy, engine, monkeypatch):
    for provider in social_login.PROVIDERS:
        monkeypatch.delenv(f"HEARTS_{provider.name.upper()}_CLIENT_ID", raising=False)
    with shared_client(proxy) as client:
        for name in ("apple", "kakao"):
            assert client.post(f"/api/auth/{name}/nonce").status_code in (401, 404)


def test_single_apple_audience_during_app_migration(proxy, engine, monkeypatch):
    monkeypatch.setenv("HEARTS_APPLE_CLIENT_ID", "test-apple, next-app")
    monkeypatch.setattr(social_login, "signing_key", lambda provider: lambda t: SIGNER.public_key())
    with shared_client(proxy) as client:
        old = sign_in(client, social_login.APPLE)
        new = sign_in(client, social_login.APPLE, aud="next-app")
        assert old["developer"] == new["developer"]
        path = "/api/auth/apple"
        nonce = client.post(path + "/nonce").json()["nonce"]
        for aud in ["elsewhere", ["test-apple", "elsewhere"]]:
            proof = token(social_login.APPLE, nonce, aud=aud)
            assert client.post(path, json={"id_token": proof}).status_code == 401


@pytest.mark.runtime_db
@pytest.mark.usefixtures("reopen")
@pytest.mark.parametrize("provider", social_login.PROVIDERS)
def test_optional_address_needs_signed_verification(client, provider):
    storage = client.app_state["storage"]
    address = "relay@example.invalid"
    subject = uuid4().hex

    def login(**claims):
        return sign_in(client, provider, sub=subject, **claims)

    owner = login(email=address, email_verified=False)["developer"]
    assert client.portal.call(login_email.load_emails, storage, [owner]) == {}
    assert address not in str(login(email=address, email_verified="true"))
    login()  # 재로그인 때 주소가 생략되는 경우
    login(email="fake@example.invalid", email_verified="false")
    assert client.portal.call(login_email.load_emails, storage, [owner]) == {owner: address}


@pytest.mark.parametrize("address", [None, "bad", "one@example.invalid\n", "a" * 255 + "@x"])
def test_invalid_display_address(address):
    assert login_email.verified_email({"email": address, "email_verified": True}) is None
