"""전용 호스트, 프록시, Access 서명과 이메일을 함께 검사한다."""

import time
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.dashboard_access import HOST, ORIGIN

from .api_helpers import issue, login, shared_client, web

PAGE = "/dashboard/index.html"
SCRIPT = "/dashboard/dashboard.js"
AWS = "/runs/dashboard/aws"
USAGE = "/runs/dashboard/usage"
HEADER = "Cf-Access-Jwt-Assertion"
EMAIL = "operator@example.invalid"
ADMIN = {"Host": HOST, "Origin": ORIGIN}


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def config(proxy, engine, monkeypatch, key):
    monkeypatch.delenv("HEARTS_DASHBOARD_AWS", raising=False)
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv("HEARTS_DASHBOARD_TEAM", "unit-test")
    monkeypatch.setenv("HEARTS_DASHBOARD_AUD", "iris-unit")
    monkeypatch.setenv("HEARTS_DASHBOARD_EMAILS", f" {EMAIL.upper()} , other@example.invalid ")
    monkeypatch.setattr(
        jwt.PyJWKClient,
        "get_signing_key_from_jwt",
        lambda self, token: SimpleNamespace(key=key.public_key()),
    )


@pytest.fixture
def dashboard(proxy, config):
    with shared_client(proxy) as client:
        yield client


def signed(key, **changes):
    now = int(time.time())
    payload = {
        "iss": "https://unit-test.cloudflareaccess.com",
        "aud": ["iris-unit"],
        "email": EMAIL,
        "iat": now - 5,
        "exp": now + 60,
        "type": "app",
        "sub": "someone",
    } | changes
    return ADMIN | {HEADER: jwt.encode(payload, key, algorithm="RS256", headers={"kid": "unit"})}


def test_verified_operator_can_open_page_and_aws_without_record_storage(dashboard, key):
    allowed = signed(key)
    page = dashboard.get(PAGE, headers=allowed)
    script = dashboard.get(SCRIPT, headers=allowed)
    assert "text/html" in page.headers["content-type"] and "./dashboard.js" in page.text
    assert "javascript" in script.headers["content-type"] and "runs/dashboard/aws" in script.text
    assert "demo.js" not in script.text and "snapshot.json" not in script.text
    for response in (page, script):
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-content-type-options"] == "nosniff"
        csp = response.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "connect-src 'self'" in csp
        assert "script-src 'self'" in csp and "'unsafe-inline'" not in csp

    result = dashboard.get(AWS, headers=allowed, params={"hours": 1})
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    body = result.json()
    assert body["hours"] == 1 and not body["enabled"]
    assert body["logs"]["status"] == body["metrics"]["status"] == "disabled"
    assert dashboard.get("/runs/dashboard", headers=allowed).status_code == 404
    assert dashboard.get("/runs/metrics", headers=allowed).status_code == 200


def test_reject_unverifiable_session_and_email_spoof(dashboard, key):
    for changes in (
        {"email": "else@example.invalid"},
        {"email": None},
        {"aud": ["other"]},
        {"iss": "https://unit-test.cloudflareaccess.com.evil.invalid"},
        {"exp": 1},
        {"iat": int(time.time()) + 80},
        {"type": "service"},
        {"sub": ""},
    ):
        denied = signed(key, **changes) | {"Cf-Access-Authenticated-User-Email": EMAIL}
        assert dashboard.get(PAGE, headers=denied).status_code == 403
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    allowed = signed(key)
    for denied in (
        ADMIN,
        ADMIN | {HEADER: "invalid"},
        signed(wrong_key),
        allowed | {"X-Hearts-User": "dev1"},
        allowed | {"X-Forwarded-Proto": "http"},
        allowed | {"X-Hearts-Proxy-Key": "invalid"},
        allowed | {"Origin": "https://unrelated.invalid"},
        allowed | {"X-API-Key": "invalid"},
        [*allowed.items(), (HEADER, allowed[HEADER])],
    ):
        assert dashboard.get(PAGE, headers=denied).status_code == 403


def test_absent_configuration_denies_even_signed_tokens(config, key, proxy, monkeypatch):
    for setting in ("AUD", "TEAM", "EMAILS"):
        with monkeypatch.context() as patch:
            patch.delenv("HEARTS_DASHBOARD_" + setting)
            with shared_client(proxy) as client:
                assert client.get(PAGE, headers=signed(key)).status_code == 403


def test_operator_usage_has_no_names_or_key_material_and_no_admin_writes(dashboard, key):
    issued = issue(dashboard, "owner1")
    allowed = signed(key)
    result = dashboard.get(USAGE, headers=allowed, params={"days": 7})
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert issued["api_key"] not in result.text and "owner1" not in result.text
    row = result.json()["keys"][0]
    assert "usage" in row and set(row) <= {"usage", "daily_budget"}
    for path in ("/developer/keys", "/config", "/runs/records", "/health", "/api/runs"):
        assert dashboard.get(path, headers=allowed).status_code == 404
    for path in ("/developer/keys", "/runs", "/login", "/runs/record-consent"):
        assert dashboard.post(path, headers=allowed, json={}).status_code == 404
    denied = dashboard.delete("/developer/answer-reports/" + str(uuid4()), headers=allowed)
    assert denied.status_code == 404
    path = "/runs/records/search"
    assert dashboard.post(path, headers=allowed, json={}).status_code == 404
    assert dashboard.post(path, headers=allowed, content="{}").status_code == 403
    del allowed["Origin"]
    assert dashboard.post(path, headers=allowed, json={}).status_code == 403


def test_basic_session_and_api_key_never_grant_access(dashboard):
    paths = (PAGE, SCRIPT, "/runs/dashboard", AWS, USAGE)
    for path in paths:
        for name in ("dev1", "dev2"):
            assert dashboard.get(path, headers=web(name)).status_code == 403
    issued = issue(dashboard, "dev1")
    for path in (PAGE, SCRIPT, AWS, USAGE):
        response = dashboard.get("/api" + path, headers={"X-API-Key": issued["api_key"]})
        assert response.status_code == 404
    login(dashboard, issued)
    for path in paths:
        response = dashboard.get(path)
        assert response.status_code == 403
        assert response.headers["cache-control"] == "no-store"
