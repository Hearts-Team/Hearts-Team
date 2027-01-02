"""전용 호스트, 프록시, Access 서명과 이메일을 함께 검사한다."""

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.dashboard_access import HOST, ORIGIN
from app.core.developer_keys import issue as issue_key
from app.core.developer_keys import keys
from app.core.key_usage import Counts, today, usage_id
from app.runtime import run_records

from .api_helpers import expire_keys, issue, login, shared_client, wait_for_run, web
from .run_helpers import new_scope

PAGE = "/dashboard/index.html"
SCRIPT = "/dashboard/dashboard.js"
AWS = "/runs/dashboard/aws"
USAGE = "/runs/dashboard/usage"
ACCOUNTS = "/runs/dashboard/accounts"
INSPECT = "/runs/dashboard/inspect"
HEADER = "Cf-Access-Jwt-Assertion"
EMAIL = "operator@example.invalid"
ADMIN = {"Host": HOST, "Origin": ORIGIN}


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def config(proxy, engine, monkeypatch, key):
    monkeypatch.delenv("HEARTS_DASHBOARD_AWS", raising=False)
    monkeypatch.delenv("HEARTS_DASHBOARD_INSPECT_OWNER", raising=False)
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
    paths = (
        PAGE,
        SCRIPT,
        "/runs/dashboard",
        AWS,
        USAGE,
        INSPECT,
        ACCOUNTS,
        "/dashboard/accounts.js",
    )
    for path in paths:
        for name in ("dev1", "dev2"):
            assert dashboard.get(path, headers=web(name)).status_code == 403
    issued = issue(dashboard, "dev1")
    for path in (PAGE, SCRIPT, AWS, USAGE, INSPECT, ACCOUNTS, "/dashboard/accounts.js"):
        response = dashboard.get("/api" + path, headers={"X-API-Key": issued["api_key"]})
        assert response.status_code == 404
    login(dashboard, issued)
    for path in paths:
        response = dashboard.get(path)
        assert response.status_code == 403
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("owner", ["", "unknown@example.invalid", EMAIL + ",other@example.invalid"])
def test_inspector_requires_one_explicit_allowlisted_owner(proxy, config, key, monkeypatch, owner):
    monkeypatch.setenv("HEARTS_DASHBOARD_INSPECT_OWNER", owner)
    with shared_client(proxy) as client:
        records = AsyncMock(spec=run_records.RunRecords)
        client.app_state["storage"] = replace(client.app_state["storage"], records=records)
        headers = signed(key)
        assert client.get(INSPECT, headers=headers).json() == {
            "enabled": False,
            "can_manage": False,
        }
        assert client.post(INSPECT, json={"enabled": True}, headers=headers).status_code == 403
        path = f"/runs/records/{uuid4()}?inspect=true"
        assert client.get(path, headers=headers).status_code == 403
        assert not records.method_calls


def test_inspector_owner_jwt_and_strict_payload(proxy, config, key, monkeypatch):
    monkeypatch.setenv("HEARTS_DASHBOARD_INSPECT_OWNER", f" {EMAIL.upper()} ")
    with shared_client(proxy) as client:
        owner = signed(key)
        other = signed(key, email="other@example.invalid") | {
            "Cf-Access-Authenticated-User-Email": EMAIL
        }
        # 저장소가 없으면 메모리 설정으로 대체하지 않는다.
        assert client.get(INSPECT, headers=owner).json() == {"enabled": False, "can_manage": False}
        assert client.post(INSPECT, json={"enabled": False}, headers=owner).status_code == 503
        records = AsyncMock(spec=run_records.RunRecords)
        records.inspector_enabled.return_value = True
        client.app_state["storage"] = replace(client.app_state["storage"], records=records)
        assert client.get(INSPECT, headers=other).json() == {"enabled": True, "can_manage": False}
        for denied in (other, web(), {k: v for k, v in owner.items() if k != "Origin"}):
            assert client.post(INSPECT, json={"enabled": False}, headers=denied).status_code == 403
        for body in (
            b"{}",
            b'{"enabled":1}',
            b'{"enabled":"false"}',
            b'{"enabled":false,"enabled":true}',
            b'{"enabled":true,"extra":"private"}',
            b'[["enabled",true]]',
            b'{"enabled":',
        ):
            result = client.post(
                INSPECT, headers=owner | {"Content-Type": "application/json"}, content=body
            )
            assert result.status_code == 422 and "private" not in result.text
        records.set_inspector.assert_not_awaited()
        result = client.post(INSPECT, headers=owner, json={"enabled": False})
        assert result.headers["cache-control"] == "no-store"
        assert result.json() == {"enabled": False, "can_manage": True}
        records.set_inspector.assert_awaited_once_with(False)


@pytest.mark.runtime_db
def test_inspector_persists_and_audits_only_consented_reads(
    proxy, config, reopen, key, monkeypatch
):
    monkeypatch.setenv("HEARTS_DASHBOARD_INSPECT_OWNER", EMAIL)
    prefix = f"inspector_test_{uuid4().hex}"
    monkeypatch.setattr(run_records, "_INSPECTOR", prefix)
    owner, viewer = signed(key), signed(key, email="other@example.invalid", sub="viewer")
    scope, run_id = new_scope(), uuid4()
    path = f"/runs/records/{run_id}"
    inspect = path + "?inspect=true"

    async def seed():
        async with reopen() as storage:
            await storage.records.decide(scope, True)
            storage.records.bind(scope, run_id)("request", message="합성 입력")
            await storage.records._queue.join()

    async def cleanup():
        async with reopen() as storage:
            await storage.records.decide(scope, False)
            await storage.store.adelete((prefix,), "settings")

    asyncio.run(seed())
    try:
        with shared_client(proxy) as client:
            assert client.get(INSPECT, headers=owner).json() == {
                "enabled": True,
                "can_manage": True,
            }
            assert client.get(inspect, headers=web()).status_code == 403
            assert client.get(inspect + "&inspect=false", headers=viewer).status_code == 422
            assert (
                client.get(f"/runs/records/{uuid4()}?inspect=true", headers=viewer).status_code
                == 404
            )
            result = client.get(inspect, headers=viewer)
            assert result.headers["cache-control"] == "no-store"
            assert result.json()[0]["data"]["message"] == "합성 입력"
            client.post(INSPECT, headers=owner, json={"enabled": False}).raise_for_status()
        with shared_client(proxy) as client:
            assert client.get(INSPECT, headers=viewer).json() == {
                "enabled": False,
                "can_manage": False,
            }
            assert client.get(inspect, headers=viewer).status_code == 403
            assert client.get(path, headers=viewer).status_code == 200
            client.post(INSPECT, headers=owner, json={"enabled": True}).raise_for_status()

        async def revoke():
            async with reopen() as storage:
                async with storage.store.conn.connection() as conn:
                    rows = await conn.execute(
                        "SELECT count(*) n FROM runtime.run_record_access "
                        "JOIN runtime.run_records USING (record_id) WHERE run_id=%s AND operation='show'",
                        (run_id,),
                    )
                    assert (await rows.fetchone())["n"] == 2
                await storage.records.decide(scope, False)

        asyncio.run(revoke())
        with shared_client(proxy) as client:
            assert client.get(inspect, headers=viewer).status_code == 404
    finally:
        asyncio.run(cleanup())


def test_live_accounts_join_keys_runs_and_cost_without_raw_identifiers(dashboard, engine, key):
    allowed = signed(key)
    client = dashboard
    assert client.get(ACCOUNTS, headers=allowed).json()["accounts"] == []
    assert client.get("/dashboard/accounts.js", headers=allowed).status_code == 200
    assert client.get(ACCOUNTS, headers=ADMIN).status_code == 403
    assert client.post(ACCOUNTS, headers=allowed).status_code == 404
    first = issue(client, "alpha")
    second = issue(client, "alpha")
    apple = issue_key(engine, "apple:" + "f" * 64)
    expire_keys(engine, keys.c.id == UUID(first["id"]))
    for kid, n in [(UUID(first["id"]), 1), (UUID(second["id"]), 2), (apple.id, 90)]:
        client.app_state["storage"].usage.record(
            usage_id(kid),
            today(),
            "test",
            "test",
            Counts(requests=n, inputs=n, cost_nano=n * 10**7),
        )

    owner = {"X-API-Key": second["api_key"]}
    reply = client.post("/api/runs", headers=owner, json={"message": "일정 알려줘", "mode": "mock"})
    path = "/api/runs/" + reply.raise_for_status().json()["run_id"]
    wait_for_run(client, path, "waiting_clarification", headers=owner)

    def roster():
        response = client.get(ACCOUNTS, headers=allowed)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        for secret in ["일정 알려줘", "alpha", apple.developer, first["id"], second["api_key"]]:
            assert secret not in response.text
        rows = response.json()["accounts"]
        assert len(rows) == 2
        return {r["provider"]: r for r in rows}

    rows = roster()
    assert rows["apple"]["current"] == []
    row = rows["team"]
    assert row["email"] is None and row["has_access"] and row["last_used_at"]
    assert len(row["current"]) == 1 and row["current"][0]["status"] == "waiting_answer"
    assert row["current"][0]["channel"] == "app"
    assert "recent" not in row and "usage" not in row
    detail = client.get(ACCOUNTS, params={"account": row["id"]}, headers=allowed).json()
    assert detail["usage"]["requests"] == 3
    assert detail["usage"]["known_cost_usd"] == 0.03
    assert detail["recent"] == [] and not detail["history_available"]
    assert client.get(ACCOUNTS + "?account=alpha", headers=allowed).status_code == 404
    client.post(path + "/cancel", headers=owner).raise_for_status()
    wait_for_run(client, path, "cancelled", headers=owner)
    expire_keys(engine, keys.c.id == UUID(second["id"]))
    after = roster()["team"]
    assert after["id"] == row["id"] and not after["has_access"] and not after["current"]


def test_email_outage_keeps_live_status_private(dashboard, key, monkeypatch):
    from psycopg import OperationalError

    issue(dashboard, "alpha")
    monkeypatch.setattr(
        "app.dashboard_accounts.load_emails",
        AsyncMock(side_effect=OperationalError("sensitive detail")),
    )
    result = dashboard.get(ACCOUNTS, headers=signed(key))
    assert result.json()["email_error"]
    assert result.json()["accounts"][0]["email"] is None
    assert "sensitive detail" not in result.text
