"""유료 호출 없이 공통 예산·모델 선택·전송 경계를 확인한다."""

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage

from app.core import budget, gateway
from app.core.bedrock_limiter import BedrockQueueTimeout, shared_limiter
from app.core.budget import BudgetExceeded, Limits, Reservation
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole, ModelRoutes
from app.core.usage import UsageTracker, transmission

MODEL = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=100)
PRIVATE = "SYNTHETIC_PRIVATE_CONTENT"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "spend.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    return path


def balances(path):
    with sqlite3.connect(path) as db:
        return dict(db.execute("SELECT bucket, amount FROM spend"))


def test_routes_default_and_explicit(monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_extract":"luna","mail_classify":"nova"}')
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
    routes = ModelRoutes.load("openai")
    assert routes.select(ModelRole.AGENT) == OPENAI_MODEL_ID
    assert routes.select(ModelRole.MEMORY_SELECT) == OPENAI_MODEL_ID
    assert routes.select(ModelRole.MEMORY_EXTRACT) == LUNA_MODEL_ID
    assert routes.select(ModelRole.MAIL_CLASSIFY) == "global.amazon.nova-2-lite-v1:0"
    assert ModelRoutes.load("mock").select(ModelRole.MEMORY_SELECT) == "mock"
    assert ModelRoutes.load("openai", legacy=True).overrides == {}
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"invalid":"nova"}')
    with pytest.raises(ValueError, match="HEARTS_LLM_MODELS"):
        ModelRoutes.load()


def test_two_workers_cannot_spend_the_same_balance(ledger):
    async def compete():
        return await asyncio.gather(
            *(budget.reserve(Limits.load(), uuid4(), False, 600_000_000) for _ in range(2)),
            return_exceptions=True,
        )

    results = asyncio.run(compete())
    assert sum(isinstance(r, Reservation) for r in results) == 1
    assert [str(r) for r in results if isinstance(r, BudgetExceeded)] == ["daily"]
    assert sorted(balances(ledger).values()) == [600_000_000, 600_000_000]


def test_kst_rollover_charges_original_day_and_keeps_run_limit(ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0.9")
    now = datetime(2030, 1, 1, 23, 59, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    run_id = uuid4()
    first = Reservation.reserve(Limits.load(), run_id, False, 800_000_000)
    now += timedelta(minutes=1)
    first.settle(400_000_000)
    with pytest.raises(BudgetExceeded, match="run"):
        Reservation.reserve(Limits.load(), run_id, False, 500_000_001)
    Reservation.reserve(Limits.load(), uuid4(), False, 900_000_000)
    assert balances(ledger)["daily:2030-01-01"] == 400_000_000
    assert balances(ledger)["daily:2030-01-02"] == 900_000_000


def test_missing_usage_holds_reservation_and_does_not_log_text(ledger, caplog):
    tracker = UsageTracker()
    options = {"tools": [{"description": PRIVATE}]}

    async def send():
        with gateway.step(ModelRole.AGENT, tracker):
            async with transmission(MODEL, [HumanMessage(PRIVATE)], options) as (_, usage):
                usage.observe(SimpleNamespace(usage_metadata=None))

    with caplog.at_level(logging.INFO, logger="uvicorn.error.hearts.events"):
        asyncio.run(send())
    assert tracker.summary().estimated_cost_usd is None
    amount = balances(ledger)[f"run:{tracker.run_id}"]
    assert amount > budget.estimate([HumanMessage(PRIVATE)], {}, 100, (1000, 5000))
    assert str(tracker.run_id) in caplog.text
    assert PRIVATE not in caplog.text and PRIVATE.encode() not in ledger.read_bytes()


def test_unknown_price_and_queue_timeout_never_send(ledger):
    tracker = UsageTracker()
    unpriced = SimpleNamespace(region_name="test", model_id="no-price", max_tokens=100)

    async def run():
        with gateway.step(ModelRole.AGENT, tracker):
            with pytest.raises(BudgetExceeded, match="unknown_price"):
                async with transmission(unpriced, [], {}):
                    pytest.fail("단가 없음")
            shared_limiter().timeout = 0
            with pytest.raises(BedrockQueueTimeout):
                async with transmission(MODEL, [], {}):
                    pytest.fail("전송 전 만료")

    asyncio.run(run())
    assert tracker.summary() is None
    assert not ledger.exists()


def test_invalid_budget_and_unavailable_ledger_fail_closed(ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "1")
    with pytest.raises(ValueError):
        Limits.load()
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "-1")
    with pytest.raises(ValueError):
        Limits.load()
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(ledger / "missing"))
    with pytest.raises(BudgetExceeded, match="ledger_unavailable"):
        Reservation.reserve(Limits.load(), uuid4(), False, 1)


def test_older_summary_does_not_invent_role_data():
    original = UsageTracker().snapshot()
    original.pop("roles")
    original.pop("memory_calls")
    tracker = UsageTracker(original)
    assert tracker.roles is None and tracker.memory_calls == 0


def test_parallel_memory_calls_share_the_run_but_have_separate_roles(ledger):
    tracker = UsageTracker()

    async def request(role, barrier):
        with gateway.step(role, tracker):
            async with transmission(MODEL, [], {}) as (_, response):
                await asyncio.wait_for(barrier.wait(), timeout=3)
                response.observe(
                    SimpleNamespace(usage_metadata={"input_tokens": 10, "output_tokens": 2})
                )

    async def run():
        barrier = asyncio.Barrier(2)
        await asyncio.gather(
            request(ModelRole.MEMORY_SELECT, barrier), request(ModelRole.MEMORY_EXTRACT, barrier)
        )

    asyncio.run(run())
    summary = UsageTracker(tracker.snapshot()).summary()
    assert summary.total_requests == summary.memory_calls == 2
    assert summary.retries == summary.agent_calls == 0
    assert {row.role for row in summary.roles} == {"memory_select", "memory_extract"}
    assert balances(ledger)[f"run:{tracker.run_id}"] == 40000


def test_stream_does_not_retry_after_first_chunk():
    from botocore.exceptions import ClientError
    from langchain_core.messages import AIMessageChunk

    received = []

    class BrokenStream:
        async def astream(self, messages):
            yield AIMessageChunk(content="partial")
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "ConverseStream")

    with pytest.raises(ClientError):
        asyncio.run(
            gateway.stream(
                role=ModelRole.ANSWER,
                model=BrokenStream(),
                messages=["test"],
                on_chunk=received.append,
                delays=(0,),
            )
        )
    assert len(received) == 1
