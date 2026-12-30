"""개인 키·서버·백그라운드 일 한도를 인증·실행·사용량 조회 경로에서 확인한다."""

import asyncio
import json
import sqlite3
from contextlib import closing
from uuid import UUID, uuid4

from app.core.budget import NANO
from app.core.key_usage import usage_id
from app.core.quota import QuotaManager

from .api_helpers import HOST, MANAGE, issue, shared_client, stream_result, wait_for_run, web
from .openai_helpers import call, message, response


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
    return stream_result(stream.text)["summary"]


def test_web_api_share_personal_limit_and_everyone_shares_server_limit(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.40")
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "0.50")
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0.10")
    sent, replies = api
    replies.extend(_reply(cents) for cents in (20, 5, 15, 10))
    origin = {"Origin": f"https://{HOST}"}
    with shared_client(proxy) as c:
        first, second = issue(c), issue(c, "dev2")
    a = {"X-API-Key": first["api_key"], "X-Key-Id": second["id"]}
    b = {"X-API-Key": second["api_key"]}
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_OVERRIDES", json.dumps({first["id"]: "0.25"}))
    monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", first["id"])

    with shared_client(proxy) as c:
        assert c.post("/login", headers=origin | a).status_code == 204
        warning = _run(c, "/api/runs", a)
        assert warning["budget_alerts"] == [{"scope": "user", "status": "warning"}]
        assert c.get("/runs/usage?days=7").json()["daily_budget"] == {
            "limit_usd": 0.25,
            "spent_usd": 0.20,
            "reserved_usd": 0,
            "remaining_usd": 0.05,
            "status": "warning",
        }
        final = _run(c, "/runs", origin)
        assert final["event_type"] == "task_completed"
        assert final["budget_alerts"] == [{"scope": "user", "status": "exhausted"}]

    # 재시작해도 한도를 다 쓴 사람만 막히고 다른 사람은 계속 사용할 수 있다.
    with shared_client(proxy) as c:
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
        assert "background_daily_budget" not in mine.json()
        for key in (first, second):
            assert key["id"] not in mine.text and key["api_key"] not in mine.text
            assert str(usage_id(UUID(key["id"]))) not in mine.text

        team = c.get(MANAGE + "?usage_days=1", headers=web()).json()
        assert team["daily_budget"]["status"] == "exhausted"
        assert team["background_daily_budget"]["remaining_usd"] == 0.10
        assert team["daily_budget"]["spent_usd"] == team["total"]["estimated_cost_usd"] == 0.5
        assert team["total"]["requests"] == 4
        by_key = {row["id"]: row["daily_budget"] for row in team["keys"]}
        assert by_key[first["id"]]["status"] == "exhausted"
        assert by_key[second["id"]] == mine.json()["daily_budget"]

        assert c.post("/login", headers=origin | a).status_code == 204
        reader = c.get("/runs/usage/team?days=1").json()
        assert reader["total"] == team["total"] and "daily_budget" not in reader
        assert "background_daily_budget" not in reader
        assert all("daily_budget" not in row for row in reader["keys"])
        personal = c.get("/runs/usage").json()
        assert personal["daily_budget"] == by_key[first["id"]]
        assert "background_daily_budget" not in personal


def test_settlement_counts_once_with_unwritable_legacy_usage(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    sent, replies = api
    replies.append(_reply(10))
    with shared_client(proxy) as c:
        key = issue(c)
        auth = {"X-API-Key": key["api_key"]}
        assert c.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 0
        with closing(sqlite3.connect(c.app_state["storage"].usage.path)) as legacy:
            legacy.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON daily_usage "
                "BEGIN SELECT RAISE(ABORT, 'offline'); END"
            )
            assert _run(c, "/api/runs", auth)["event_type"] == "task_completed"
    with shared_client(proxy) as c:
        mine = c.get("/api/runs/usage", headers=auth).json()
        team = c.get(MANAGE + "?usage_days=1", headers=web()).json()
        assert mine["daily_budget"]["spent_usd"] == mine["total"]["known_cost_usd"] == 0.1
        assert mine["daily_budget"]["reserved_usd"] == 0
        assert mine["total"]["requests"] == len(sent) == 1
        assert team["keys"][0]["usage"] == team["total"] == mine["total"]


def test_admin_background_budget_from_unset_through_settlement(
    proxy, engine, budget_path, monkeypatch
):
    monkeypatch.delenv("HEARTS_LLM_DAILY_USD", raising=False)
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    with shared_client(proxy) as c:
        url = MANAGE + "?usage_days=1"
        unset = c.get(url, headers=web())
        assert unset.status_code == 200 and "background_daily_budget" not in unset.json()
        monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "15")
        disabled = c.get(url, headers=web()).json()["background_daily_budget"]
        assert disabled["limit_usd"] == disabled["remaining_usd"] == 0

        monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "3")
        quotas = QuotaManager()
        hold = asyncio.run(quotas.reserve(None, run_id=uuid4(), amount=NANO, background=True))
        pending = c.get(MANAGE + "?usage_days=30", headers=web()).json()
        assert pending["background_daily_budget"] == {
            "limit_usd": 3,
            "spent_usd": 0,
            "reserved_usd": 1,
            "remaining_usd": 2,
            "status": "ok",
        }
        assert pending["daily_budget"]["remaining_usd"] == 14
        asyncio.run(quotas.settle(hold, NANO // 4))
        settled = c.get(url, headers=web()).json()
        background = settled["background_daily_budget"]
        assert background["spent_usd"] == settled["daily_budget"]["spent_usd"] == 0.25
        assert background["reserved_usd"] == 0
        assert background["remaining_usd"] == 2.75
        assert settled["daily_budget"]["remaining_usd"] == 14.75
        assert settled["total"]["requests"] == 0  # 키별 합계에는 포함하지 않는다.


def test_answer_with_another_key_cannot_bypass_original_limit(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.25")
    sent, replies = api
    replies.append(_reply(25, call("ask_user", question="요일을 선택해 주세요.", options=[])))
    with shared_client(proxy) as c:
        a = {"X-API-Key": issue(c)["api_key"]}
        b = {"X-API-Key": issue(c)["api_key"]}
        start = c.post("/api/runs", headers=a, json={"message": "일정", "mode": "openai"})
        path = "/api/runs/" + start.json()["run_id"]
        view = wait_for_run(c, path, "waiting_clarification", headers=a)
        answer = {"question_id": view["clarification"]["question_id"], "text": "월요일"}
        assert c.post(path + "/answer", headers=b, json=answer).status_code == 200
        stream = c.get(path + "/events", headers=b)
        summary = stream_result(stream.text)["summary"]
        assert summary["failure_code"] == "BUDGET_EXCEEDED"
        assert len(sent) == 1
        assert c.get("/api/runs/usage", headers=b).json()["daily_budget"]["spent_usd"] == 0.25


def test_new_key_does_not_give_the_same_person_a_new_budget(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.25")
    sent, replies = api
    replies.extend([_reply(25), _reply(5)])
    with shared_client(proxy) as c:
        old = issue(c)
        assert _run(c, "/api/runs", {"X-API-Key": old["api_key"]})["event_type"] == "task_completed"
        assert c.delete(f"{MANAGE}/{old['id']}", headers=web()).status_code == 204
        # 서버가 이미 다른 키를 본 뒤에 새 키를 받아도 같은 잔액을 쓴다.
        new = {"X-API-Key": issue(c)["api_key"]}
        assert c.get("/api/runs/usage", headers=new).json()["daily_budget"]["remaining_usd"] == 0
        assert _run(c, "/api/runs", new)["failure_code"] == "BUDGET_EXCEEDED"
    # 다시 켠 서버에서도 이어지고, 다른 사람의 잔액은 줄지 않는다.
    with shared_client(proxy) as c:
        assert _run(c, "/api/runs", new)["failure_code"] == "BUDGET_EXCEEDED"
        assert len(sent) == 1
        other = {"X-API-Key": issue(c, "dev2")["api_key"]}
        assert _run(c, "/api/runs", other)["event_type"] == "task_completed"
        spent = c.get("/api/runs/usage", headers=other).json()["daily_budget"]["spent_usd"]
        assert spent == 0.05
