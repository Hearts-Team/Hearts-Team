"""키별 일 한도와 서버 한도를 실제 인증·실행·사용량 조회 경로에서 확인한다."""

import json
import time
from uuid import UUID

from fastapi.testclient import TestClient

from app.core.key_usage import usage_id
from app.main import create_app

from .test_developer_keys import HOST, MANAGE, issue, web
from .test_developer_keys import engine as engine
from .test_developer_keys import proxy as proxy
from .test_openai import api as api
from .test_openai import call, message, response


def _reply(cents, output=None):
    # Terra 일반 입력 1만 토큰당 1센트. 출력 4개의 단가는 입력 20개와 같다.
    reply = response(output or message("완료"))
    inputs = 10_000 * cents - 20
    reply["json"]["usage"].update(input_tokens=inputs, total_tokens=inputs + 4)
    return reply


def _run(client, path, headers):
    run = client.post(path, headers=headers, json={"message": "테스트", "mode": "openai"})
    assert run.status_code == 202
    stream = client.get(f"{path}/{run.json()['run_id']}/events", headers=headers)
    return json.loads(stream.text.split("event: result\ndata: ")[-1])["summary"]


def test_web_api_share_key_limit_and_all_keys_share_server_limit(
    proxy, engine, api, tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.40")
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "0.50")
    sent, replies = api
    replies.extend(_reply(cents) for cents in (20, 5, 15, 10))
    origin = {"Origin": f"https://{HOST}"}
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as c:
        first, second = issue(c), issue(c)  # 같은 소유자의 서로 다른 키
    a = {"X-API-Key": first["api_key"], "X-Key-Id": second["id"]}
    b = {"X-API-Key": second["api_key"]}
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_OVERRIDES", json.dumps({first["id"]: "0.25"}))
    monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", first["id"])

    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as c:
        assert c.post("/login", headers=origin | a).status_code == 204
        warning = _run(c, "/api/runs", a)
        assert warning["budget_alerts"] == [{"scope": "key", "status": "warning"}]
        assert c.get("/runs/usage?days=7").json()["daily_budget"] == {
            "limit_usd": 0.25,
            "spent_usd": 0.20,
            "reserved_usd": 0,
            "remaining_usd": 0.05,
            "status": "warning",
        }
        final = _run(c, "/runs", origin)
        assert final["event_type"] == "task_completed"
        assert final["budget_alerts"] == [{"scope": "key", "status": "exhausted"}]

    # 재시작해도 소진된 키만 막히고 두 번째 키는 계속 사용할 수 있다.
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as c:
        assert _run(c, "/api/runs", a)["failure_code"] == "BUDGET_EXCEEDED"
        assert len(sent) == 2
        warning = _run(c, "/api/runs", b)
        assert warning["budget_alerts"] == [{"scope": "server", "status": "warning"}]
        final = _run(c, "/api/runs", b)
        assert final["event_type"] == "task_completed"
        assert final["budget_alerts"] == [{"scope": "server", "status": "exhausted"}]
        assert _run(c, "/api/runs", b)["failure_code"] == "BUDGET_EXCEEDED"
        assert len(sent) == 4

        mine = c.get("/api/runs/usage", headers=b)
        assert mine.json()["daily_budget"] == {
            "limit_usd": 0.40,
            "spent_usd": 0.25,
            "reserved_usd": 0,
            "remaining_usd": 0.15,
            "status": "ok",
        }
        assert "server" not in mine.text and "keys" not in mine.json()
        for key in (first, second):
            assert key["id"] not in mine.text and key["api_key"] not in mine.text
            assert str(usage_id(UUID(key["id"]))) not in mine.text

        team = c.get(MANAGE + "?usage_days=1", headers=web()).json()
        assert team["daily_budget"]["status"] == "exhausted"
        assert team["daily_budget"]["spent_usd"] == team["total"]["estimated_cost_usd"] == 0.5
        assert team["total"]["requests"] == 4
        by_key = {row["id"]: row["daily_budget"] for row in team["keys"]}
        assert by_key[first["id"]]["status"] == "exhausted"
        assert by_key[second["id"]] == mine.json()["daily_budget"]

        assert c.post("/login", headers=origin | a).status_code == 204
        reader = c.get("/runs/usage/team?days=1").json()
        assert reader["total"] == team["total"] and "daily_budget" not in reader
        assert all("daily_budget" not in row for row in reader["keys"])
        assert c.get("/runs/usage").json()["daily_budget"] == by_key[first["id"]]


def test_answer_with_another_key_cannot_bypass_original_limit(
    proxy, engine, api, tmp_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.25")
    sent, replies = api
    replies.append(_reply(25, call("ask_user", question="요일을 선택해 주세요.", options=[])))
    with TestClient(create_app(), base_url=f"https://{HOST}", headers=proxy) as c:
        a = {"X-API-Key": issue(c)["api_key"]}
        b = {"X-API-Key": issue(c)["api_key"]}
        start = c.post("/api/runs", headers=a, json={"message": "일정", "mode": "openai"})
        path = "/api/runs/" + start.json()["run_id"]
        deadline = time.monotonic() + 3
        while (view := c.get(path, headers=a).json())["status"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert view["status"] == "waiting_clarification"
        answer = {"question_id": view["clarification"]["question_id"], "text": "월요일"}
        assert c.post(path + "/answer", headers=b, json=answer).status_code == 200
        stream = c.get(path + "/events", headers=b)
        summary = json.loads(stream.text.split("event: result\ndata: ")[-1])["summary"]
        assert summary["failure_code"] == "BUDGET_EXCEEDED"
        assert len(sent) == 1
        assert c.get("/api/runs/usage", headers=b).json()["daily_budget"]["spent_usd"] == 0
