"""가상 모델로 실제 앱의 실행을 끝낸 뒤, 팀이 읽는 수치와 로그를 대조한다."""

import sqlite3
from collections import Counter

import pytest

from app.core.metrics import MetricsLedger

from .api_helpers import HOST, issue, login, shared_client, wait_for_run, web
from .openai_helpers import call, message, response

PATH = "/runs/metrics"
PRIVATE = "synthetic-private-message"


@pytest.fixture
def deployed(proxy, engine, budget_path, api, monkeypatch):
    """같은 볼륨을 쓰는 공용 서버를 배포 이름만 바꿔 다시 켠다."""
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_MAIN_MODEL", raising=False)

    def start(release):
        monkeypatch.setenv("HEARTS_RELEASE", release)
        return shared_client(proxy)

    return start


def ask(client, auth, replies=None):
    """replies가 있으면 일정을 조회하고 답하는 OpenAI 실행, 없으면 Mock 실행이다."""
    if replies is not None:
        found = response(call("get_schedule", day="월요일"))
        replies.extend([found, response(message(PRIVATE))])
    mode = "mock" if replies is None else "openai"
    body = {"message": f"월요일 일정 {PRIVATE}", "mode": mode}
    run = client.post("/api/runs", json=body, headers=auth).raise_for_status().json()
    wait_for_run(client, f"/api/runs/{run['run_id']}", "completed", headers=auth, timeout=20)
    return run


def test_team_reads_the_same_totals_as_the_logs(deployed, api, run_logs, budget_path):
    sent, replies = api
    with deployed("pr-7") as client:
        first, second = issue(client), issue(client, "dev2")
        mine, theirs = ({"X-API-Key": item["api_key"]} for item in (first, second))
        mock = ask(client, mine)
        runs = [ask(client, auth, replies) for auth in (mine, mine, theirs)]
        report = client.get("/api" + PATH, headers=mine).raise_for_status()
        # 누가 읽어도 팀 전체의 같은 수치다. 개인별로 나누지 않는다.
        assert client.get("/api" + PATH, headers=theirs).json() == report.json()
        assert client.get(PATH, headers=web()).json() == report.json()
        login(client, second)
        assert client.get(PATH).json() == report.json()
        assert report.headers["cache-control"] == "no-store"

    body = report.json()
    assert body["release"] == "pr-7" and body["persistent"] is True
    steps = {step["step"]: step for step in body["steps"]}
    logged, outcomes = Counter(), Counter()
    for row in run_logs():
        if row["run_id"] != mock["run_id"]:
            detail = {"tool": row.get("tool_name"), "llm": row.get("role")}.get(row["stage"])
            name = f"{row['stage']}.{detail}" if detail else row["stage"]
            logged[name, row["status"]] += 1
            if "tool_outcome" in row and row["status"] == "completed":
                outcomes[row["tool_outcome"]] += 1
    assert {
        (name, status): count
        for name, step in steps.items()
        for status, count in step["statuses"].items()
    } == logged
    assert steps["task"]["calls"] == 3 and steps["task"]["failed"] == 0
    assert steps["task"]["p95_ms"] >= steps["tool.get_schedule"]["p95_ms"]
    assert steps["tool.get_schedule"]["outcomes"] == outcomes and outcomes.total() == 3
    usage = [step["usage"] for step in steps.values() if step["usage"]]
    assert sum(row["sent"] for row in usage) == len(sent) == 6
    assert sum(row["input_tokens"] for row in usage) == 6 * 12
    assert all(row["missing_usage"] == row["missing_cost"] == 0 for row in usage)

    with sqlite3.connect(f"{budget_path}.metrics") as db:
        rows = db.execute("SELECT * FROM metric_cells").fetchall()
    stored = report.text + str(rows)
    assert len(rows) > len(steps)
    for run in runs:
        assert run["run_id"] not in stored and run["task_id"] not in stored
    for value in (PRIVATE, "dev1", "dev2", first["id"], first["api_key"], "월요일"):
        assert value not in stored


def test_totals_survive_a_deployment(deployed, api):
    _, replies = api
    with deployed("pr-7") as client:
        auth = {"X-API-Key": issue(client)["api_key"]}
        ask(client, auth, replies)
    with deployed("not a release") as client:
        ask(client, auth, replies)
        body = client.get("/api" + PATH, headers=auth, params={"days": 1}).json()
    assert body["release"] is None
    assert body["start_date"] == body["end_date"] == body["first_date"]
    (task,) = [step for step in body["steps"] if step["step"] == "task"]
    assert task["calls"] == 2 and task["unfinished"] == 0


def test_only_the_team_reads_a_valid_period(deployed, monkeypatch):
    with deployed("pr-7") as client:
        auth = {"X-API-Key": issue(client)["api_key"]}
        assert client.get("/api" + PATH).status_code == 401
        assert client.get(PATH).status_code == 401
        for query in ("days=0", "days=91", "days=x", "person=dev1"):
            assert client.get(f"/api{PATH}?{query}", headers=auth).status_code == 422
        empty = client.get(f"/api{PATH}?days=90", headers=auth).raise_for_status().json()
        assert empty["steps"] == empty["changes"] == empty["priorities"] == []
        origin = {"Origin": f"https://{HOST}"}
        assert client.post("/api" + PATH, headers=auth | origin).status_code == 405

        def broken(ledger, start):
            raise sqlite3.OperationalError(PRIVATE)

        monkeypatch.setattr(MetricsLedger, "cells", broken)
        failed = client.get("/api" + PATH, headers=auth)
        assert failed.status_code == 503 and PRIVATE not in failed.text


def test_local_playground_keeps_mock_runs_out(client):
    run = client.post("/runs", json={"message": "월요일 일정", "mode": "mock"}).json()
    wait_for_run(client, f"/runs/{run['run_id']}", "completed", timeout=20)
    body = client.get(PATH).raise_for_status().json()
    assert body["persistent"] is False and body["steps"] == []
