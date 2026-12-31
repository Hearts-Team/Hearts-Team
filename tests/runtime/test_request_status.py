"""생성 요청의 접수 조회는 입력 본문과 실행 경로를 사용하지 않는다."""

from unittest.mock import Mock, call
from uuid import uuid4

from app.playground import scope_for
from app.runtime.queue.commands import Rejected
from app.runtime.queue.receipts import Intake, Status

from .api_helpers import issue, shared_client, web

UNKNOWN = {"state": "unknown_outcome"}


def test_request_status_no_intake_does_not_recover_or_resubmit_legacy_runs(client):
    body = {"request_id": str(uuid4()), "message": "월요일 일정", "mode": "mock"}
    accepted = client.post("/runs", json=body)
    assert accepted.status_code == 202
    reply = client.post("/runs/status", json={"request_id": body["request_id"]})
    assert reply.status_code == 200 and reply.json() == UNKNOWN
    assert reply.headers["cache-control"] == "no-store"
    repeated = client.post("/runs", json=body)
    assert repeated.status_code == 202 and repeated.json()["run_id"] == accepted.json()["run_id"]


def test_request_status_only_reads_the_registered_intake(client, monkeypatch):
    intake = Mock(spec=Intake)
    monkeypatch.setattr(client.app.state, "runtime_intake", intake, raising=False)
    key, run = uuid4(), uuid4()
    body = {"request_id": str(key)}
    intake.request_status.side_effect = [
        Status(state="accepted", run_id=run),
        Status(state="rejected"),
        Rejected(503, "LOOKUP_UNAVAILABLE"),
        Rejected(403, "FORBIDDEN"),
    ]
    for state in ({"state": "accepted", "run_id": str(run)}, {"state": "rejected"}, UNKNOWN):
        response = client.post("/runs/status", json=body)
        assert response.status_code == 200 and response.json() == state
    denied = client.post("/runs/status", json=body)
    assert denied.status_code == 403 and str(run) not in denied.text
    assert "FORBIDDEN" not in denied.text
    assert intake.mock_calls == [call.request_status(scope_for("local", "local"), key)] * 4


def test_request_status_requires_authenticated_original_scope(proxy, engine):
    with shared_client(proxy) as client:
        key, run = uuid4(), uuid4()
        path = "/api/runs/status"
        body = {"request_id": str(key)}
        owner = {"X-API-Key": issue(client)["api_key"]}
        other = {"X-API-Key": issue(client, "dev2")["api_key"], "X-Hearts-User": "dev1"}
        intake = Mock(spec=Intake)
        client.app.state.runtime_intake = intake

        async def lookup(scope, request_id):
            if scope == scope_for("api", "dev1") and request_id == key:
                return Status(state="accepted", run_id=run)
            return Status(state="unknown_outcome")

        intake.request_status.side_effect = lookup
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, headers=web(), json=body).status_code == 401
        intake.request_status.assert_not_awaited()
        accepted = client.post(path, headers=owner, json=body)
        assert accepted.json() == {"state": "accepted", "run_id": str(run)}
        assert client.post(path, headers=other, json=body).json() == UNKNOWN
        assert client.post("/runs/status", headers=web(), json=body).json() == UNKNOWN
        assert intake.request_status.await_args_list == [
            call(scope_for("api", "dev1"), key),
            call(scope_for("api", "dev2"), key),
            call(scope_for("basic", "dev1"), key),
        ]
        public = client.get("/_hearts/openapi.json").json()["paths"]
        assert "post" in public[path] and "/runs/status" not in public


def test_request_status_rejects_extra_fields_without_echo(proxy, engine):
    with shared_client(proxy) as client:
        intake = Mock(spec=Intake)
        client.app.state.runtime_intake = intake
        owner = {"X-API-Key": issue(client)["api_key"]}
        key = str(uuid4())
        for path, headers in (("/runs/status", web()), ("/api/runs/status", owner)):
            for body in (
                {"request_id": key, "message": "private-input"},
                {"request_id": key, "scope": {"user_id": "private-input"}},
                {"request_id": "private-input"},
            ):
                response = client.post(path, headers=headers, json=body)
                assert response.status_code == 422 and "private-input" not in response.text
            query = client.post(path + "?owner=other", headers=headers, json={"request_id": key})
            assert query.status_code == 422
        intake.request_status.assert_not_awaited()
