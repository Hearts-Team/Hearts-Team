"""사용량은 인증한 키 기준이다. SDK 응답과 키는 모두 테스트 전용이다."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError

from app.core import key_usage
from app.core.budget import BudgetExceeded
from app.core.config import OPENAI_MODEL_ID
from app.core.developer_keys import digest, keys
from app.core.key_usage import Counts, UsageLedger, usage_id
from app.core.quota import QuotaSubject
from app.core.usage import UsageTracker, model_step, track_request, transmission, using

from .api_helpers import HOST, MANAGE, expire_keys, issue, login, shared_client, wait_for_run, web
from .openai_helpers import call, message, response

TEAM = "/runs/usage/team"


@pytest.fixture
def team_keys(proxy, engine, monkeypatch):
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    monkeypatch.delenv("HEARTS_TEAM_USAGE_KEY_ID", raising=False)
    with shared_client(proxy) as c:
        return issue(c), issue(c), issue(c, "dev2")


def test_team_usage_only_for_the_selected_web_session(team_keys, proxy, engine, monkeypatch):
    viewer, same_owner, other = team_keys
    monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", viewer["id"])
    with shared_client(proxy) as c:
        auth = {"X-API-Key": viewer["api_key"]}
        origin = {"Origin": f"https://{HOST}"}
        assert c.get(TEAM).status_code == 401
        assert c.get(TEAM, headers=auth).status_code == 401
        login(c, viewer)
        config = c.get("/config").json()
        assert config["team_usage"] is True and config["developer_keys"] is False
        assert c.get(TEAM).status_code == 200
        assert c.post(TEAM, headers=origin).status_code == 405
        assert c.get(MANAGE + "?usage_days=7").status_code == 403
        assert c.post(MANAGE, headers=origin, json={"developer": "test"}).status_code == 403
        assert c.delete(MANAGE + "/" + other["id"], headers=origin).status_code == 403
        api_config = c.get("/api/config", headers=auth)
        assert api_config.status_code == 200 and api_config.json().get("team_usage", False) is False
        assert c.get("/api" + TEAM, headers=auth).status_code == 404
        assert "/api" + TEAM not in c.get("/_hearts/openapi.json").json()["paths"]
        for basic in (web(), web("dev2")):
            assert c.get("/config", headers=basic).json()["team_usage"] is False
            assert c.get(TEAM, headers=basic).status_code == 403
        login(c, same_owner)
        assert c.get("/config").json()["team_usage"] is False
        assert c.get(TEAM).status_code == 403
        assert c.get(TEAM, headers=auth | {"X-Key-Id": viewer["id"]}).status_code == 403
        login(c, other)
        assert c.get(TEAM).status_code == 403

    monkeypatch.setenv("DEVELOPER_KEYS_ADMIN", "")
    monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", same_owner["id"])
    with shared_client(proxy) as restarted:
        login(restarted, viewer)
        assert restarted.get("/config").json()["team_usage"] is False
        assert restarted.get(TEAM).status_code == 403
        login(restarted, same_owner)
        config = restarted.get("/config").json()
        assert config["team_usage"] is True and config["developer_keys"] is False
        assert restarted.get(TEAM).status_code == 200
        expire_keys(engine, keys.c.id == UUID(same_owner["id"]))
        assert restarted.get(TEAM).status_code == 401


def test_team_usage_matches_admin_totals_with_short_ids(team_keys, proxy, monkeypatch):
    viewer, _, other = team_keys
    monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", viewer["id"])
    now = date(2026, 1, 31)
    monkeypatch.setattr(key_usage, "today", lambda: now)
    with shared_client(proxy) as c:
        login(c, viewer)
        ledger = c.app_state["storage"].usage
        for item, age in ((viewer, 0), (other, 6), (other, 29)):
            ledger.record(
                usage_id(UUID(item["id"])),
                now - timedelta(days=age),
                "openai",
                OPENAI_MODEL_ID,
                Counts(requests=1, inputs=5, cost_nano=10),
            )
        assert c.get("/runs/usage").json()["total"]["requests"] == 1
        assert c.get(TEAM + "?days=1").json()["total"]["requests"] == 1
        month = c.get(TEAM).json()
        assert month == c.get(TEAM + "?days=30").json()
        assert month["total"]["requests"] == 3
        for invalid in ("days=0", "days=31", "key_id=" + viewer["id"]):
            assert c.get(TEAM + "?" + invalid).status_code == 422
        team = c.get(TEAM + "?days=7")
        assert team.headers["cache-control"] == "no-store"
        admin = c.get(MANAGE + "?usage_days=7", headers=web()).json()
        assert admin["total"]["requests"] == 2
        assert {row["id"]: row["developer"] for row in admin["keys"]} == {
            item["id"]: item["developer"] for item in team_keys
        }
        for row in admin["keys"]:
            assert set(row) == {"id", "developer", "usage"}
            row["id"] = row["id"][:8]
        assert team.json() == admin
        assert c.delete(MANAGE + "/" + viewer["id"], headers=web()).status_code == 204
        assert c.get(TEAM).status_code == 401


def test_team_usage_requires_a_complete_configured_id(team_keys, proxy, monkeypatch):
    viewer = team_keys[0]
    for value in (None, viewer["id"][:8], viewer["id"].replace("-", ""), "invalid"):
        if value is not None:
            monkeypatch.setenv("HEARTS_TEAM_USAGE_KEY_ID", value)
        with shared_client(proxy) as c:
            login(c, viewer)
            assert c.get("/config").json()["team_usage"] is False
            assert c.get(TEAM).status_code == 403


def test_meter_is_key_specific_across_web_api_and_restart(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.delenv("HEARTS_LOG_KEY_ID", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    sent, responses = api
    reply = response(message("테스트 답변"))
    reply["json"]["usage"]["input_tokens_details"]["cached_tokens"] = 10
    responses.extend([reply, response(message("테스트 답변"))])
    with shared_client(proxy) as c:
        first, other = issue(c), issue(c)
        headers = {"X-API-Key": first["api_key"], "X-Key-Id": other["id"]}
        second = {"X-API-Key": other["api_key"], "X-Hearts-User": "dev1"}
        origin = {"Origin": f"https://{HOST}"}
        assert c.post("/login", headers=origin | headers).status_code == 204
        assert c.get("/api/runs/usage").status_code == 401
        assert c.get("/runs/usage", headers=web()).status_code == 403
        for invalid in ("days=0", "days=31", "key_id=" + first["id"]):
            assert c.get("/api/runs/usage?" + invalid, headers=second).status_code == 422
        for path, auth in (("/api/runs", headers), ("/runs", origin)):
            run = c.post(path, headers=auth, json={"message": "테스트 입력", "mode": "openai"})
            events = path + "/" + run.json()["run_id"] + "/events"
            for _ in range(2):
                body = c.get(events, headers=auth).text
                assert "task_completed" in body and "usage_key_id" not in body
        assert len(sent) == 2
        mine = c.get("/api/runs/usage?days=7", headers=headers)
        assert mine.headers["cache-control"] == "no-store"
        assert mine.json() == c.get("/runs/usage?days=7").json()
        total = mine.json()["total"]
        assert total["requests"] == 2
        assert total["total_tokens"] == 32 and total["cache_read_tokens"] == 10
        assert total["estimated_cost_usd"] == 0.0000545
        assert total["cache_savings_usd"] == 0.0000095
        assert mine.json()["models"][0]["model_id"] == OPENAI_MODEL_ID
        assert c.get("/api/runs/usage", headers=second).json()["total"]["requests"] == 0
        assert c.get(MANAGE + "?usage_days=7").status_code == 403
        assert c.get(MANAGE + "?usage_days=7", headers=web("dev2")).status_code == 403
        assert c.get("/api" + MANAGE + "?usage_days=7", headers=second).status_code == 404
        assert c.delete(MANAGE + "/" + first["id"], headers=web()).status_code == 204
        assert c.get("/runs/usage").status_code == 401
        assert c.get("/api/runs/usage", headers=headers).status_code == 401
        schema = c.get("/_hearts/openapi.json").json()
        assert "/api/runs/usage" in schema["paths"] and "TeamUsage" not in str(schema)
    with shared_client(proxy) as c:
        team = c.get(MANAGE + "?usage_days=7", headers=web())
        assert team.json()["persistent"] and team.json()["total"] == total
        rows = {row["id"]: row["usage"] for row in team.json()["keys"]}
        assert rows[first["id"]] == total and rows[other["id"]]["requests"] == 0
        assert first["api_key"] not in team.text and digest(first["api_key"]) not in team.text
    stored = budget_path.with_name(budget_path.name + ".usage").read_bytes()
    for value in (
        first["id"],
        first["api_key"],
        digest(first["api_key"]),
        "dev1",
        "테스트 입력",
        "테스트 답변",
    ):
        assert value not in mine.text and value.encode() not in stored
    assert str(usage_id(UUID(first["id"]))) not in mine.text + team.text


def test_only_original_key_can_resume_and_is_charged(proxy, engine, api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    sent, replies = api
    replies.extend(
        [
            response(call("ask_user", question="요일을 선택해 주세요.", options=[])),
            response(message("확인했습니다.")),
        ]
    )
    with shared_client(proxy) as c:
        first = {"X-API-Key": issue(c)["api_key"]}
        second = {"X-API-Key": issue(c)["api_key"]}
        start = c.post("/api/runs", headers=first, json={"message": "일정 조회", "mode": "openai"})
        path = "/api/runs/" + start.json()["run_id"]
        view = wait_for_run(c, path, "waiting_clarification", headers=first)
        assert c.get("/api/runs/usage", headers=first).json()["total"]["requests"] == 1
        answer = {"question_id": view["clarification"]["question_id"], "text": "월요일"}
        assert c.post(path + "/answer", headers=second, json=answer).status_code == 403
        assert c.get(path + "/events", headers=second).status_code == 403
        assert len(sent) == 1
        assert c.post(path + "/answer", headers=first, json=answer).status_code == 200
        assert "task_completed" in c.get(path + "/events", headers=first).text
        assert c.get("/api/runs/usage", headers=first).json()["total"]["requests"] == len(sent) == 2
        assert c.get("/api/runs/usage", headers=second).json()["total"]["requests"] == 0


def test_storage_failure_does_not_retry_or_report_zero(proxy, engine, api, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "missing" / "budget.sqlite"))
    sent, replies = api
    replies.append(response(message("테스트")))
    with shared_client(proxy) as c:
        key = {"X-API-Key": issue(c)["api_key"]}
        run = c.post("/api/runs", headers=key, json={"message": "질문", "mode": "openai"})
        assert (
            "task_completed"
            in c.get("/api/runs/" + run.json()["run_id"] + "/events", headers=key).text
        )
        assert len(sent) == 1
        assert c.get("/api/runs/usage", headers=key).status_code == 503
        assert c.get(MANAGE + "?usage_days=1", headers=web()).status_code == 503
        assert c.get(MANAGE, headers=web()).status_code == 200


def test_window_and_concurrent_writers(budget_path, monkeypatch):
    now = date(2026, 1, 1)
    monkeypatch.setattr(key_usage, "today", lambda: now)
    key = uuid4()
    a, b = UsageLedger(), UsageLedger()

    def add(i):
        (a if i % 2 else b).record(
            key, now, "openai", OPENAI_MODEL_ID, Counts(requests=1, inputs=2, cost_nano=1)
        )

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(add, range(12)))
        now += timedelta(days=6)
        a.record(key, now, "unknown", "other", Counts(requests=1, outputs=7, unpriced=1))
        assert b.report(1, key)[0].total.total_tokens == 7
        week = a.report(7, key)[0]
        assert week.total.requests == 13 and week.total.total_tokens == 31
        assert week.total.estimated_cost_usd is None and week.total.known_cost_usd == 12e-9
        assert len(week.models) == 2
        now += timedelta(days=24)
        assert a.report(30, key)[0].total.requests == 1
        with closing(sqlite3.connect(a.path)) as db:
            assert db.execute("SELECT count(*) FROM daily_usage").fetchone()[0] == 1
    finally:
        a.close()
        b.close()


def test_failed_aggregate_rolls_back_settlement_without_resending(
    budget_path, monkeypatch, run_logs
):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    key = usage_id(uuid4())
    subject = QuotaSubject.key(key)
    tracker = UsageTracker(quota_subject=subject)
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=32)

    async def send():
        with using(tracker):
            async with transmission(model, [], {}) as (_, response):
                response.usage = dict(input_tokens=10, output_tokens=3)

    with closing(UsageLedger()) as ledger:
        tracker.meter = ledger, key
        asyncio.run(send())
        with closing(sqlite3.connect(budget_path)) as db:
            db.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON daily_usage "
                "BEGIN SELECT RAISE(ABORT, 'offline'); END"
            )
        asyncio.run(send())
        row = tracker.quotas.daily_budgets([subject])[subject]
        total = ledger.report(1, key)[0].total
        assert row.reserved_usd > 0
        assert row.spent_usd == total.known_cost_usd == 0.000025
        assert total.requests == 1 and tracker.summary().total_requests == 2
        assert any(r.get("error_code") == "ledger_unavailable" for r in run_logs())


def test_transmission_only_once_per_send_and_unknown_totals(monkeypatch, tmp_path):
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    ledger, key = UsageLedger(), uuid4()
    tracker = UsageTracker()
    tracker.meter = ledger, key
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=32)

    async def scenario():
        with using(tracker), model_step():
            with pytest.raises(ClientError):
                async with transmission(model, [], {}):
                    raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
            async with transmission(model, [], {}) as (_, usage):
                for inputs in (1, 42):
                    usage.observe(
                        SimpleNamespace(usage_metadata={"input_tokens": inputs, "output_tokens": 3})
                    )
        with using(tracker), model_step(browser=True):
            async with transmission(model, [], {}):
                pass
            monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
            monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
            with pytest.raises(BudgetExceeded):
                async with transmission(model, [], {}):
                    pytest.fail("예산 거부 시 전송 금지")

    try:
        asyncio.run(scenario())
        summary = ledger.report(1, key)[0].total
        assert summary.requests == 3 and summary.retries == 1
        assert summary.total_tokens == 45 and summary.missing_usage_requests == 1
        assert summary.estimated_cost_usd is None and summary.known_cost_usd == 0.000057
    finally:
        ledger.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_mixed_known_and_unknown_sends_agree_across_all_totals(legacy, monkeypatch):
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    saved = UsageTracker().snapshot()
    if legacy:
        saved["roles"] = None
    tracker, key = UsageTracker(saved), uuid4()
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=32)
    usages = (
        # 쓰기 할증만 있으면 절감액이 음수다.
        dict(input_tokens=10, output_tokens=1, input_token_details={"cache_creation": 2}),
        # 입력보다 많은 캐시 읽기는 토큰만 합산하고 비용은 추정하지 않는다.
        dict(input_tokens=20, output_tokens=3, input_token_details={"cache_read": 30}),
        None,
    )

    async def scenario():
        with using(tracker), model_step():
            for usage in usages:
                async with transmission(model, [], {}) as (_, response):
                    response.usage = usage
            with pytest.raises(ClientError):
                async with transmission(model, [], {}):
                    raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")

    with closing(UsageLedger()) as ledger:
        tracker.meter = ledger, key
        asyncio.run(scenario())
        counts = ledger.report(1)[1][key]
    assert counts == Counts(
        requests=4,
        retries=3,
        inputs=30,
        outputs=4,
        writes=2,
        cost_nano=15_500,
        savings_nano=-500,
        missing=1,
        unknown_cache=1,
        unpriced=2,
    )
    state = UsageTracker(tracker.snapshot()).snapshot()
    (total,) = state["models"]
    assert total == dict(
        region="openai",
        model_id=OPENAI_MODEL_ID,
        requests=4,
        missing=1,
        inputs=30,
        outputs=4,
        reads=0,
        writes=2,
        standard_nano=50_000,
        savings_nano=-500,
        unknown_cache=True,
    )
    if legacy:
        assert state["roles"] is None
    else:
        assert state["roles"] == [total | dict(role="agent", retries=3)]


def test_overlapping_requests_keep_live_counts_and_unknown_savings():
    region, model_id = "ap-northeast-2", "apac.amazon.nova-lite-v1:0"
    tracker = UsageTracker()
    with track_request(region, model_id, tracker=tracker) as first:
        with track_request(region, model_id, tracker=tracker) as second:
            live = tracker.summary()
            assert live is not None
            assert live.total_requests == 2 and live.input_tokens is None
            # 쓰기 단가가 없는 모델이라 차액을 알 수 없다.
            second.usage = dict(
                input_tokens=10, output_tokens=1, input_token_details={"cache_creation": 2}
            )
        # 먼저 끝난 요청이 아직 진행 중인 요청의 미확인 표시를 지우면 안 된다.
        pending = tracker.summary()
        assert pending is not None and pending.input_tokens is None
        first.usage = dict(input_tokens=20, output_tokens=2)
    summary = UsageTracker(tracker.snapshot()).summary()
    assert summary is not None and summary.roles is not None
    for row in (summary, summary.models[0], summary.roles[0]):
        assert (row.input_tokens, row.output_tokens, row.cache_write_tokens) == (30, 3, 2)
        assert row.standard_cost_usd == 0.000002982
        assert row.estimated_cost_usd is row.cache_savings_usd is None
