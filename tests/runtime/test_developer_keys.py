"""공용 서버의 프록시·웹·API 인증 경계와 키 수명 주기를 확인한다."""

import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.contracts import ClarificationAnswer
from app.core.developer_keys import digest, keys
from app.core.playground_sessions import COOKIE, SESSION_SECONDS
from app.main import create_app
from deploy.issue_keys import prepare

HOST = "192.0.2.10"
MANAGE = "/developer/keys"


@pytest.fixture
def proxy(monkeypatch):
    secret = secrets.token_hex(32)
    monkeypatch.setenv("PLAYGROUND_MODE", "shared")
    monkeypatch.setenv("DEVELOPER_KEYS_ADMIN", "dev1")
    monkeypatch.setenv("PLAYGROUND_HOST", HOST)
    monkeypatch.setenv("PLAYGROUND_PROXY_KEY", secret)
    monkeypatch.delenv("DEVELOPER_KEYS_DATABASE_URL", raising=False)
    return {"X-Forwarded-Proto": "https", "X-Hearts-Proxy-Key": secret}


@pytest.fixture
def engine(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path}/keys.db"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = sa.create_engine(url)
    monkeypatch.setattr("app.playground.key_database", lambda: store)
    return store


@pytest.fixture
def client(proxy, engine):
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as client:
        yield client


def web(user="dev1"):
    return {"Origin": f"https://{HOST}", "X-Hearts-User": user}


def issue(client, user="dev1"):
    response = client.post(MANAGE, headers=web(), json={"developer": user})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_disabled_without_key_store(proxy):
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        assert client.get("/config", headers=web()).json()["developer_keys"] is False
        assert client.get(MANAGE, headers=web()).status_code == 404
        assert client.get("/api/config", headers=web()).status_code == 404


def test_management_requires_web_identity_and_same_origin(client):
    body = {"developer": "test"}
    assert client.post(MANAGE, json=body).status_code == 403
    assert client.post(MANAGE, headers={"X-Hearts-User": "dev1"}, json=body).status_code == 403
    assert client.post(MANAGE, headers=web(), json=body | {"owner": "dev2"}).status_code == 422
    assert client.post(MANAGE, headers=web(), json={"developer": " "}).status_code == 422
    item = issue(client)
    headers = {"X-API-Key": item["api_key"]}
    assert client.get(MANAGE, headers=headers).status_code == 403
    assert client.post(MANAGE, headers=headers, json=body).status_code == 403
    assert client.get("/api/developer/keys", headers=headers).status_code == 404
    path = MANAGE + "/" + item["id"]
    assert client.delete(path, headers=web() | {"Origin": "https://example.org"}).status_code == 403
    assert client.delete(path, headers={"X-Hearts-User": "dev1"}).status_code == 403
    assert client.delete(path, headers=web("dev2")).status_code == 403
    assert client.get(MANAGE, headers=web("dev2")).status_code == 403
    assert client.post(MANAGE, headers=web("dev2"), json=body).status_code == 403
    assert client.get("/config", headers=web("dev2")).json()["developer_keys"] is False
    assert client.get("/config", headers=web()).json()["developer_keys"] is True


def test_secret_only_once_and_revocation(client, engine, proxy):
    item = issue(client)
    token = item["api_key"]
    header = {"X-API-Key": token}
    with engine.connect() as conn:
        row = conn.execute(sa.select(keys)).mappings().one()
        assert row.digest == digest(token) and token not in str(row)
    assert client.get("/api/config", headers=header).json()["developer_keys"] is False
    listing = client.get(MANAGE, headers=web())
    assert token not in listing.text and digest(token) not in listing.text
    assert listing.json()[0]["developer"] == "dev1"
    assert listing.json()[0]["last_used_at"] is not None
    assert listing.json()[0]["id"] == item["id"]
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as restarted:
        assert restarted.get("/api/config", headers=header).status_code == 200
        assert restarted.delete(MANAGE + "/" + item["id"], headers=web()).status_code == 204
    assert client.get("/api/config", headers=header).status_code == 401
    assert client.get(MANAGE, headers=web()).json()[0]["revoked_at"] is not None


def test_expiration_and_limit_per_developer(client, engine):
    first, *others = [issue(client) for _ in range(5)]
    assert client.post(MANAGE, headers=web(), json={"developer": "dev1"}).status_code == 409
    issue(client, "dev2")
    with engine.begin() as conn:
        conn.execute(
            keys.update()
            .where(keys.c.digest == digest(first["api_key"]))
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
    assert client.get("/api/config", headers={"X-API-Key": first["api_key"]}).status_code == 401
    issue(client)


@pytest.mark.parametrize("voice", [False, True])
def test_authenticated_api_runs_and_isolation(client, voice):
    owner = {"X-API-Key": issue(client)["api_key"]}
    other = {"X-API-Key": issue(client, "dev2")["api_key"], "X-Hearts-User": "dev1"}
    body = {"message": "월요일 일정", "mode": "mock", "voice": voice, "request_id": str(uuid4())}
    for headers in [{}, web(), {"X-API-Key": "invalid"}]:
        assert client.post("/api/runs", headers=headers, json=body).status_code == 401
    assert client.get("/api/config", headers=list(owner.items()) * 2).status_code == 401
    for override in [
        {"X-Hearts-Proxy-Key": "wrong"},
        {"Host": "example.org"},
        {"X-Forwarded-Proto": "http"},
        {"Origin": "https://example.org"},
    ]:
        assert client.post("/api/runs", headers=owner | override, json=body).status_code == 403
    run = client.post("/api/runs", headers=owner, json=body)
    assert run.status_code == 202
    path = "/runs/" + run.json()["run_id"]
    assert client.get(path, headers=web()).status_code == 404
    path = "/api" + path
    assert client.get(path, headers=other).status_code == 404
    assert client.get(path + "/events", headers=other).status_code == 404
    assert client.post(path + "/cancel", headers=other).status_code == 404
    events = client.get(path + "/events", headers=owner).text
    assert "task_completed" in events
    assert ("event: sentence" in events) is voice
    rotated = {"X-API-Key": issue(client)["api_key"]}
    assert client.get(path, headers=rotated).json()["status"] == "completed"
    retry = client.post("/api/runs", headers=rotated, json=body)
    assert retry.status_code == 202 and retry.json()["run_id"] == run.json()["run_id"]
    assert body["request_id"] not in retry.text
    assert client.post(path + "/cancel", headers=owner).status_code == 200


def test_answer_requires_owner_and_current_choice_and_capacity(client, monkeypatch):
    owner = {"X-API-Key": issue(client)["api_key"]}
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    first = client.post(
        "/api/runs", headers=owner, json={"message": "일정 알려줘", "mode": "mock"}
    ).json()
    path = "/api/runs/" + first["run_id"]
    until = time.monotonic() + 3
    while time.monotonic() < until:
        waiting = client.get(path, headers=owner).json()
        if waiting["status"] != "running":
            break
        time.sleep(0.01)
    assert waiting["status"] == "waiting_clarification"
    q = waiting["clarification"]
    assert q["preview"]["options"][1]["label"] == "화요일"
    body = {"question_id": q["question_id"], "option_id": q["preview"]["options"][1]["id"]}

    def submit(data, headers=owner):
        return client.post(path + "/answer", json=data, headers=headers)

    assert submit(body, {}).status_code == 401
    assert submit(body, other).status_code == 404
    decision = {"approve": True, "approval_id": q["question_id"]}
    assert client.post(path + "/decision", headers=owner, json=decision).status_code == 409
    assert submit(body | {"question_id": first["run_id"]}).status_code == 409
    for fields in (
        {"option_id": "forged"},
        {"text": "화요일"},
        {},
        {"text": " ", "option_id": "opt_2"},
        {"option_id": "opt_2", "text": "화요일"},
        {"approve": True},
    ):
        assert submit({"question_id": q["question_id"], **fields}).status_code == 422
    with monkeypatch.context() as patch:
        patch.setattr("app.runtime.runs.MAX_ACTIVE", 0)
        assert submit(body).status_code == 429
    assert client.get(path, headers=owner).json()["clarification"] == q
    assert submit(body).status_code == 200
    assert submit(body).status_code == 409
    final = client.get(path + "/events", headers=owner).text
    assert final.count("event: clarification") == 1 and q["preview"]["title"] not in final
    result = client.get(path, headers=owner).json()
    assert result["status"] == "completed" and "화요일" in result["message"]
    assert result["task_id"] == first["task_id"] and result["clarification"] is None


def test_unavailable_store_fails_closed_without_breaking_playground(client, engine):
    token = issue(client)["api_key"]
    keys.drop(engine)
    denied = client.get("/api/config", headers={"X-API-Key": token})
    assert denied.status_code == 503 and token not in denied.text
    assert client.get(MANAGE, headers=web()).status_code == 503
    assert client.get("/config", headers=web()).status_code == 200
    assert client.get("/health").status_code == 200


def test_batch_keys_outside_git_and_separate_from_web(tmp_path, monkeypatch, proxy, engine):
    directory = tmp_path / "private"
    prepare(directory, ["팀원1", "팀원2"])
    assert directory.stat().st_mode & 0o077 == 0
    sql = (directory / "register.hearts-keys.sql").read_text()
    for file in directory.glob("*.hearts-key"):
        token = file.read_text().strip()
        assert file.stat().st_mode & 0o077 == 0
        assert digest(token) in sql and token not in sql
    with pytest.raises(FileExistsError):
        prepare(directory, ["팀원1"])
    git_root = tmp_path / "repo"
    git_root.mkdir()
    (git_root / ".git").mkdir()
    with pytest.raises(ValueError):
        prepare(git_root / "private", ["팀원1"])
    with pytest.raises(ValueError):
        prepare(tmp_path / "bad", ["../bad"])

    # 날짜와 UUID만 SQLite에 맞춰 실제 등록 SQL을 실행한다.
    with engine.begin() as conn:
        statement = sql.replace(
            "now() + interval '30 days'", "datetime('now', '+30 days')"
        ).replace("now()", "datetime('now')")
        conn.exec_driver_sql(statement)
        conn.exec_driver_sql(statement)
        assert conn.scalar(sa.select(sa.func.count()).select_from(keys)) == 2
    monkeypatch.delenv("DEVELOPER_KEYS_ADMIN")
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        assert client.get("/config", headers=web()).json()["developer_keys"] is False
        assert client.post(MANAGE, headers=web(), json={"developer": "other"}).status_code == 405
        first, second = [
            {"X-API-Key": file.read_text().strip()} for file in directory.glob("*.hearts-key")
        ]
        run = client.post(
            "/api/runs", headers=first, json={"message": "월요일 일정", "mode": "mock"}
        )
        assert run.status_code == 202
        assert client.get("/api/runs/" + run.json()["run_id"], headers=second).status_code == 404


def test_playground_key_login_and_logout(client):
    key = issue(client)["api_key"]
    auth = {"X-API-Key": key}
    origin = {"Origin": f"https://{HOST}"}
    assert 'id="apiKey"' in client.get("/").text
    assert client.get("/login.js").status_code == 200
    assert client.get("/config", headers=auth).status_code == 401
    assert client.post("/login", headers=auth).status_code == 403
    assert (
        client.post("/login", headers=auth | {"Origin": "https://example.org"}).status_code == 403
    )
    assert client.post("/login", headers=origin | {"X-API-Key": "wrong"}).status_code == 401
    assert (
        client.post("/login", headers=origin | auth | {"X-Hearts-Proxy-Key": ""}).status_code == 403
    )

    login = client.post("/login", headers=origin | auth)
    assert login.status_code == 204 and login.headers["cache-control"] == "no-store"
    cookie = login.headers["set-cookie"]
    assert all(
        flag in cookie for flag in [COOKIE, "Secure", "HttpOnly", "SameSite=strict", "Path=/"]
    )
    assert key not in cookie and digest(key) not in cookie
    assert 'id="question"' in client.get("/").text
    config = client.get("/config").json()
    assert config["web_session"] and not config["developer_keys"]
    assert client.get(MANAGE).status_code == 403
    assert client.get("/api/config").status_code == 401
    assert client.post("/logout").status_code == 403
    stolen = client.cookies[COOKIE]
    assert client.post("/logout", headers=origin).status_code == 204
    assert COOKIE not in client.cookies
    assert client.get("/config", headers={"Cookie": f"{COOKIE}={stolen}"}).status_code == 401
    assert client.get("/api/config", headers=auth).status_code == 200


def test_web_session_run_isolation_and_revocation(client, engine):
    first = issue(client)
    other = issue(client, "dev2")
    origin = {"Origin": f"https://{HOST}"}

    def login(item):
        headers = origin | {"X-API-Key": item["api_key"]}
        assert client.post("/login", headers=headers).status_code == 204

    login(first)
    body = {"message": "월요일 일정", "mode": "mock"}
    assert client.post("/runs", json=body).status_code == 403
    run = client.post("/runs", json=body, headers=origin)
    assert run.status_code == 202
    path = "/runs/" + run.json()["run_id"]
    assert "task_completed" in client.get(path + "/events").text
    assert client.get(path, headers=web()).status_code == 404
    assert client.get("/api" + path, headers={"X-API-Key": first["api_key"]}).status_code == 404
    login(other)
    assert client.get(path + "/events").status_code == 404
    assert client.post(path + "/cancel", headers=origin).status_code == 404
    with engine.begin() as conn:
        conn.execute(
            keys.update()
            .where(keys.c.owner == "dev2")
            .values(expires_at=datetime.now(UTC) - timedelta(days=1))
        )
    assert client.get("/config").status_code == 401
    login(first)
    issue(client)
    assert client.delete(MANAGE + "/" + first["id"], headers=web()).status_code == 204
    assert client.get(path + "/events").status_code == 401
    assert 'id="apiKey"' in client.get("/").text


def test_session_timeout_does_not_revoke_key(client, monkeypatch):
    header = {"X-API-Key": issue(client)["api_key"]}
    now = 0
    monkeypatch.setattr("app.core.playground_sessions.monotonic", lambda: now)
    assert client.post("/login", headers=header | {"Origin": f"https://{HOST}"}).status_code == 204
    now = SESSION_SECONDS - 1
    assert client.get("/config").status_code == 200
    now += 1
    assert client.get("/config").status_code == 401
    assert client.get("/api/config", headers=header).status_code == 200


def test_public_schema_only_describes_developer_routes(client, proxy):
    response = client.get("/_hearts/openapi.json")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert proxy["X-Hearts-Proxy-Key"] not in response.text
    assert (
        client.get("/_hearts/openapi.json", headers={"X-Hearts-Proxy-Key": "bad"}).status_code
        == 403
    )

    doc = response.json()
    schemas = doc["components"]["schemas"]
    view = schemas["RunView"]["properties"]
    for model, key in (
        ("TaskPreview", "task_preview"),
        ("ProgressPreview", "progress_preview"),
        ("ResultPreview", "result_preview"),
    ):
        assert model in schemas and key in view and key not in schemas["StartRun"]["properties"]
    public = doc["paths"]
    assert "clarification" in view and "ClarificationPreview" in schemas
    assert "post" in public["/api/runs/{run_id}/answer"]
    assert "503" in public["/api/runs/{run_id}/answer"]["post"]["responses"]
    assert "503" in public["/api/runs/{run_id}"]["get"]["responses"]
    assert set(public) == {p for p in client.app.openapi()["paths"] if p.startswith("/api/")}
    assert doc["security"] == [{"HeartsKey": []}]
    scheme = doc["components"]["securitySchemes"]["HeartsKey"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", "X-API-Key")
    assert not any("key" in name.lower() for name in doc["components"]["schemas"])
    assert client.get("/api/config").status_code == 401
    post = public["/api/runs"]["post"]
    assert post["requestBody"]["content"]["application/json"]["example"]["mode"] == "mock"
    voice = doc["components"]["schemas"]["StartRun"]["properties"]["voice"]
    assert voice["type"] == "boolean" and voice["default"] is False
    character = doc["components"]["schemas"]["StartRun"]["properties"]["voice_character"]
    assert character["enum"] == ["woman", "man"] and character["default"] == "woman"
    config = schemas["Config"]["properties"]
    assert "browser" in config
    assert config["openai_auto"]["type"] == "boolean" and not config["openai_auto"]["default"]
    status = public["/api/runs/{run_id}"]["get"]
    assert any(p["name"] == "after" and p["in"] == "query" for p in status["parameters"])
    stream = public["/api/runs/{run_id}/events"]["get"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    assert {"202", "401", "409", "429", "503"} <= post["responses"].keys()
    assert "request_id" in schemas["StartRun"]["properties"] and "request_id" not in view


def test_public_schema_for_run_inputs(client):
    doc = client.get("/_hearts/openapi.json").json()
    schemas = doc["components"]["schemas"]
    answer = schemas["ClarificationAnswer"]
    assert answer["required"] == ["question_id"]
    assert {branch["required"][0] for branch in answer["oneOf"]} == {"option_id", "text"}
    for branch in answer["oneOf"]:
        (field,) = branch["required"]
        assert branch["properties"][field]["type"] == "string"

    path = "/api/runs/{run_id}/"
    body = doc["paths"][path + "answer"]["post"]["requestBody"]["content"]["application/json"]
    for kind, field in (("single_choice", "option_id"), ("text", "text")):
        example = body["examples"][kind]["value"]
        assert set(example) == {"question_id", field}
        ClarificationAnswer.model_validate(example)

    for route in ("answer", "decision"):
        error = doc["paths"][path + route]["post"]["responses"]["422"]
        ref = error["content"]["application/json"]["schema"]["$ref"]
        variants = schemas[ref.split("/")[-1]]["properties"]["detail"]["anyOf"]
        assert {v["type"] for v in variants} == {"array", "string"}


def test_schema_follows_router_changes(monkeypatch, proxy, engine):
    from fastapi import APIRouter

    extra = APIRouter(prefix="/runs")

    @extra.get("/added")
    def added(limit: int) -> list[int]:
        return [limit]

    monkeypatch.setattr("app.playground.router", extra)
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as api:
        paths = api.get("/_hearts/openapi.json").json()["paths"]
        assert "/api/runs" not in paths
        get = paths["/api/runs/added"]["get"]
        assert get["parameters"][0]["name"] == "limit"
        assert get["responses"]["200"]["content"]["application/json"]["schema"]["type"] == "array"


def test_phone_schema_stable_and_approval_is_private(monkeypatch, proxy, engine):
    for name in ("KAT_API_KEY", "KAT_RESULT_URL", "KAT_RESULT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    draft = {"phone_number": "01000000000", "objective": "영업시간 문의"}
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as api:
        schema = api.get("/_hearts/openapi.json").json()
        owner = {"X-API-Key": issue(api)["api_key"]}
        assert not api.get("/api/config", headers=owner).json()["phone_enabled"]
        assert api.post("/api/phone-calls", json=draft, headers=owner).status_code == 404

    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", f"https://{HOST}/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", secrets.token_hex(32))
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as api:
        assert api.get("/_hearts/openapi.json").json() == schema
        assert "/kat/result" not in schema["paths"]
        assert api.post("/kat/result", json={}).status_code == 401
        assert api.get("/api/config", headers=owner).json()["phone_enabled"]
        other = {"X-API-Key": issue(api, "dev2")["api_key"]}
        call = api.post("/api/phone-calls", json=draft, headers=owner).json()
        assert call["reporting"]
        path = f"/api/phone-calls/{call['id']}"
        assert api.get(path, headers=other).status_code == 404
        decision = path + "/decision"
        assert api.post(decision, json={"approve": True}, headers=other).status_code == 404
        assert api.post(decision, json={"approve": False}, headers=owner).json()["finished"]


def test_activity_is_private_and_separate_from_run_and_diagnostics(client, monkeypatch, caplog):
    monkeypatch.setenv("HEARTS_LOG_KEY_ID", "1")
    caplog.set_level("INFO", logger="uvicorn.error.hearts.events")
    owner = {"X-API-Key": issue(client)["api_key"]}
    other = {"X-API-Key": issue(client, "dev2")["api_key"], "X-Hearts-User": "dev1"}
    path = "/api/runs/activities"
    assert client.get(path).status_code == 401
    private = "synthetic-private-message"
    body = {"message": f"월요일 일정 {private}", "mode": "mock"}
    run = client.post("/api/runs", json=body, headers=owner).json()
    detail = f"/api/runs/{run['run_id']}"
    assert "면접" in client.get(detail + "/events", headers=owner).text
    response = client.get(path, headers=owner)
    assert response.headers["cache-control"] == "no-store"
    assert response.status_code == 200
    (item,) = response.json()["items"]
    assert item["actions"] == [{"kind": "가상 일정 조회", "outcome": "succeeded"}]
    assert item["status"] == "completed"
    assert item["activity_id"] != run["run_id"]
    for value in (
        private,
        "면접",
        "월요일",
        "dev1",
        run["run_id"],
        run["task_id"],
        owner["X-API-Key"],
        "key_id",
        "tokens",
        "message",
        "scope",
        "error_code",
    ):
        assert value not in response.text
    logs = "".join(
        r.getMessage() for r in caplog.records if r.name == "uvicorn.error.hearts.events"
    )
    assert run["run_id"] in logs and "key_id" in logs
    assert all(value not in logs for value in (private, "면접", item["activity_id"], "dev1"))

    url = f"{path}/{item['activity_id']}"
    assert client.get(path, headers=other, params={"user_id": "dev1"}).json()["items"] == []
    assert client.delete(url, headers=other).status_code == 404
    assert client.get("/runs/activities", headers=web()).json()["items"] == []
    origin = {"Origin": f"https://{HOST}"}
    assert client.post("/login", headers=owner | origin).status_code == 204
    assert client.get("/runs/activities").json()["items"] == []
    assert client.delete(url[4:]).status_code == 403
    assert client.delete(url[4:], headers=origin).status_code == 404
    rotated = {"X-API-Key": issue(client)["api_key"]}
    assert client.get(path, headers=rotated).json()["items"] == [item]
    assert client.delete(url, headers=rotated).status_code == 204
    assert client.get(path, headers=owner).json()["items"] == []
    assert client.delete(url, headers=owner).status_code == 404
    assert client.get(detail, headers=owner).json()["status"] == "completed"
    assert client.get(path, headers=owner).json()["items"] == []


def test_activity_errors_never_expose_storage_exceptions(client, monkeypatch):
    from app.runtime.activity import ActivityHistory

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic-private")

    monkeypatch.setattr(ActivityHistory, "page", fail)
    monkeypatch.setattr(ActivityHistory, "delete", fail)
    owner = {"X-API-Key": issue(client)["api_key"]}
    path = "/api/runs/activities"
    assert client.get(path + "?limit=51", headers=owner).status_code == 422
    assert client.get(path + "?offset=-1", headers=owner).status_code == 422
    for response in (
        client.get(path, headers=owner),
        client.delete(path + "/00000000-0000-4000-8000-000000000001", headers=owner),
    ):
        assert response.status_code == 503
        assert "synthetic-private" not in response.text


def test_log_key_comes_only_from_verified_credentials(client, monkeypatch, caplog):
    caplog.set_level("INFO", logger="uvicorn.error.hearts.events")
    first, second = issue(client), issue(client)
    api = {"X-API-Key": first["api_key"], "X-Key-Id": second["id"]}
    body = {"message": "synthetic-private-input", "mode": "mock"}

    def run(path, headers):
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        stream = client.get(f"{path}/{run_id}/events", headers=headers).text
        assert "task_completed" in stream and "key_id" not in stream
        records = [
            json.loads(r.getMessage())
            for r in caplog.records
            if r.name == "uvicorn.error.hearts.events" and run_id in r.getMessage()
        ]
        assert records and len({r.get("key_id") for r in records}) == 1
        return records[0].get("key_id")

    monkeypatch.delenv("HEARTS_LOG_KEY_ID", raising=False)
    assert run("/api/runs", api) is None
    monkeypatch.setenv("HEARTS_LOG_KEY_ID", "1")
    pseudonym = run("/api/runs", api)
    assert pseudonym and pseudonym != run("/api/runs", {"X-API-Key": second["api_key"]})
    assert run("/runs", web()) is None
    origin = {"Origin": f"https://{HOST}"}
    assert client.post("/login", headers=api | origin).status_code == 204
    assert run("/runs", origin) == pseudonym
    logs = "".join(
        r.getMessage() for r in caplog.records if r.name == "uvicorn.error.hearts.events"
    )
    for key in (first, second):
        for private in (key["id"], key["api_key"], digest(key["api_key"]), "dev1", body["message"]):
            assert private not in logs
