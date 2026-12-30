"""유료 호출 없이 공통 예산·모델 선택·전송 경계를 확인한다."""

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from langchain_core.messages import HumanMessage
from openai import APIConnectionError, APITimeoutError, InternalServerError

from app.core import budget, gateway, throttling
from app.core.bedrock_limiter import (
    BedrockQueueTimeout,
    EvidenceChanged,
    WaitBudget,
    shared_limiter,
    verify_evidence,
)
from app.core.budget import BudgetExceeded, Reservation
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole, ModelRoutes
from app.core.pricing import PRICES
from app.core.quota import QuotaManager, QuotaSettings
from app.core.usage import UsageTracker, track_request, transmission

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
            *(QuotaManager().reserve(None, run_id=uuid4(), amount=600_000_000) for _ in range(2)),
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
    first = asyncio.run(QuotaManager().reserve(None, run_id=run_id, amount=800_000_000))
    now += timedelta(minutes=1)
    first.settle(400_000_000)
    with pytest.raises(BudgetExceeded, match="run"):
        asyncio.run(QuotaManager().reserve(None, run_id=run_id, amount=500_000_001))
    asyncio.run(QuotaManager().reserve(None, run_id=uuid4(), amount=900_000_000))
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
    assert amount > budget.estimate(
        [HumanMessage(PRIVATE)], {}, 100, PRICES["openai", OPENAI_MODEL_ID]
    )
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
        QuotaSettings.load()
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "-1")
    with pytest.raises(ValueError):
        QuotaSettings.load()
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "0")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(ledger / "missing"))
    with pytest.raises(BudgetExceeded, match="ledger_unavailable"):
        asyncio.run(QuotaManager().reserve(None, run_id=uuid4(), amount=1))


def test_older_summary_does_not_invent_role_data():
    original = UsageTracker().snapshot()
    original.pop("roles")
    original.pop("memory_calls")
    tracker = UsageTracker(original)
    assert tracker.roles is None and tracker.memory_calls == 0


def test_previous_cache_flag_cannot_reconstruct_savings_after_resume():
    old = dict(
        region="openai", model_id=OPENAI_MODEL_ID, inputs=10, outputs=2, requests=1, cached=True
    )
    tracker = UsageTracker({"models": [old], "roles": [dict(old, role="agent")]})
    with track_request("openai", OPENAI_MODEL_ID, tracker=tracker) as response:
        response.usage = dict(
            input_tokens=10, output_tokens=2, input_token_details={"cache_read": 5}
        )
    summary = UsageTracker(tracker.snapshot()).summary()
    for row in (summary, summary.models[0], summary.roles[0]):
        assert row.standard_cost_usd == 0.00004
        assert row.cache_read_tokens is row.cache_write_tokens is None
        assert row.estimated_cost_usd is row.cache_savings_usd is None


def test_bad_cache_counts_do_not_use_another_calls_inputs_or_release_budget(ledger):
    tracker = UsageTracker()

    async def scenario():
        with gateway.step(ModelRole.AGENT, tracker):
            for reads in (0, 9):
                async with transmission(MODEL, [], {}) as (_, response):
                    response.usage = dict(
                        input_tokens=10,
                        output_tokens=1,
                        input_token_details={"cache_read": reads, "cache_creation": 2},
                    )

    asyncio.run(scenario())
    summary = tracker.summary()
    assert summary.input_tokens == 20
    assert summary.estimated_cost_usd is summary.cache_savings_usd is None
    assert summary.cache_read_tokens is summary.cache_write_tokens is None
    reserved = budget.estimate([], {}, 100, PRICES["openai", OPENAI_MODEL_ID])
    assert balances(ledger)[f"run:{tracker.run_id}"] == 15_500 + reserved


def test_long_context_uses_each_requests_size_and_scales_cached_input():
    tracker = UsageTracker()
    for inputs in (272_000, 272_001):
        with track_request("openai", LUNA_MODEL_ID, tracker=tracker) as response:
            response.usage = dict(
                input_tokens=inputs,
                output_tokens=2,
                input_token_details={"cache_read": 1000, "cache_creation": 200},
            )
    summary = tracker.summary()
    assert summary.standard_cost_usd == 0.0816027
    assert summary.cache_savings_usd == 0.000255
    assert summary.estimated_cost_usd == 0.0813477


@pytest.fixture
def auto_tracker(monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    return UsageTracker(routes=ModelRoutes.load("openai"))


def test_parallel_memory_calls_share_the_run_but_have_separate_roles(
    ledger, auto_tracker, monkeypatch
):
    tracker = auto_tracker
    build = Mock(return_value=MODEL)
    monkeypatch.setattr(gateway, "build", build)

    async def request(role, barrier):
        with gateway.step(role, tracker):
            client = await gateway.resolve(role)
            async with transmission(client, [], {}) as (_, response):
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
    build.assert_called_once()
    summary = UsageTracker(tracker.snapshot()).summary()
    assert summary.total_requests == summary.memory_calls == 2
    assert summary.retries == summary.agent_calls == 0
    assert {row.role for row in summary.roles} == {"memory_select", "memory_extract"}
    assert balances(ledger)[f"run:{tracker.run_id}"] == 40000


@pytest.mark.parametrize("cancelled", [0, 1], ids=["creator", "waiter"])
def test_cancelled_resolver_leaves_shared_build_and_other_keys_independent(
    auto_tracker, monkeypatch, cancelled
):
    async def run():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        other = object()

        def build(role, routes):
            if role == ModelRole.CHAT:
                return other
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=3)
            return MODEL

        factory = Mock(side_effect=build)
        monkeypatch.setattr(gateway, "build", factory)
        with gateway.step(ModelRole.MEMORY_SELECT, auto_tracker):
            calls = [
                asyncio.create_task(gateway.resolve(role))
                for role in (ModelRole.MEMORY_SELECT, ModelRole.MEMORY_EXTRACT)
            ]
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                calls[cancelled].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await calls[cancelled]
                assert await asyncio.wait_for(gateway.resolve(ModelRole.CHAT), timeout=2) is other
            finally:
                release.set()
            assert await calls[1 - cancelled] is MODEL
            assert await gateway.resolve(ModelRole.MEMORY_SELECT) is MODEL
            assert factory.call_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_failed_client_build_reaches_both_callers_and_allows_retry(
    auto_tracker, monkeypatch, failure
):
    build = Mock(side_effect=[failure(), MODEL])
    monkeypatch.setattr(gateway, "build", build)

    async def run():
        with gateway.step(ModelRole.MEMORY_SELECT, auto_tracker):
            results = await asyncio.gather(
                gateway.resolve(ModelRole.MEMORY_SELECT),
                gateway.resolve(ModelRole.MEMORY_EXTRACT),
                return_exceptions=True,
            )
            assert all(isinstance(result, failure) for result in results)
            assert await gateway.resolve(ModelRole.MEMORY_EXTRACT) is MODEL
            assert build.call_count == 2

    asyncio.run(run())


def test_clients_do_not_cross_restore_or_event_loops(auto_tracker, monkeypatch):
    monkeypatch.setattr(gateway, "build", lambda role, routes: object())

    async def resolve(tracker):
        with gateway.step(ModelRole.MEMORY_SELECT, tracker):
            client = await gateway.resolve(ModelRole.MEMORY_SELECT)
            assert await gateway.resolve(ModelRole.MEMORY_EXTRACT, MODEL) is MODEL
            assert await gateway.resolve(ModelRole.MEMORY_EXTRACT) is client
            return client

    async def run():
        first = await resolve(auto_tracker)
        resumed = UsageTracker(
            auto_tracker.snapshot(), run_id=auto_tracker.run_id, routes=auto_tracker.routes
        )
        assert await resolve(resumed) is not first
        return first

    first = asyncio.run(run())
    assert asyncio.run(resolve(auto_tracker)) is not first


def test_bedrock_wrapped_throttle_obeys_retry_after_and_keeps_the_shared_limit():
    error = ClientError(
        {
            "Error": {"Code": "ModelErrorException"},
            "ResponseMetadata": {"HTTPStatusCode": 424, "HTTPHeaders": {"retry-after": "120"}},
            "originalStatusCode": 429,
        },
        "Converse",
    )

    async def scenario():
        limiter = shared_limiter()
        send = AsyncMock(side_effect=error)

        async def invoke(messages):
            async with limiter.request("same") as wait:
                return await wait(send())

        with pytest.raises(ClientError) as raised:
            await gateway.invoke(
                role=ModelRole.AGENT, messages=[], model=SimpleNamespace(ainvoke=invoke)
            )
        assert raised.value is error
        assert throttling.failure_code(error) == "BEDROCK_THROTTLED"
        with pytest.raises(BedrockQueueTimeout):
            await invoke([])
        async with limiter.request("other"):
            pass
        send.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse"),
        ClientError({"Error": {"Code": "ServiceUnavailableException"}}, "Converse"),
        ClientError({"Error": {"Code": "ModelTimeoutException"}}, "Converse"),
        ClientError({"Error": {"Code": "ModelNotReadyException"}}, "ConverseStream"),
        ClientError({"ResponseMetadata": {"HTTPStatusCode": 503}}, "GetCallerIdentity"),
        ClientError(
            {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
            "Converse",
        ),
        ClientError(
            {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 529}},
            "ConverseStream",
        ),
        EndpointConnectionError(endpoint_url="https://example.invalid"),
        ReadTimeoutError(endpoint_url="https://example.invalid"),
        APIConnectionError(request=httpx.Request("POST", "https://example.invalid")),
        APITimeoutError(httpx.Request("POST", "https://example.invalid")),
    ],
)
def test_structured_failure_does_not_schedule_a_retry(monkeypatch, error):
    defer = AsyncMock()
    monkeypatch.setattr("app.core.bedrock_limiter.defer_retry", defer)
    chain = SimpleNamespace(ainvoke=AsyncMock(side_effect=error))
    model = SimpleNamespace(with_structured_output=lambda schema: chain)
    with pytest.raises(type(error)):
        asyncio.run(
            gateway.structured(
                role=ModelRole.MEMORY_SELECT,
                schema=ModelRoutes,
                messages=[],
                model=model,
                delays=(1, 2, 4),
            )
        )
    chain.ainvoke.assert_awaited_once()
    defer.assert_not_awaited()


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize("moment", ["before_send", "first_chunk", "end", "empty_end"])
def test_stream_rebuilds_only_an_unsent_request(moment, fixed):
    """전송 전에 근거가 줄면 새 입력으로 보낸다. 발화를 시작한 답은 반복하지 않는다."""
    from langchain_core.messages import AIMessageChunk

    evidence, sent, received = ["X", "Y"], [], []
    checked = 0

    async def verify():
        nonlocal checked
        checked += 1
        if checked == {"before_send": 1, "first_chunk": 2, "end": 3, "empty_end": 2}[moment]:
            evidence.remove("X")
            raise EvidenceChanged

    async def messages():
        return list(evidence)

    class Queued:
        async def astream(self, request):
            await verify_evidence()  # transmission이 SDK 호출 직전에 하는 확인
            sent.append(request)
            if moment != "empty_end":
                yield AIMessageChunk(content="답")

    async def run():
        await gateway.stream(
            role=ModelRole.ANSWER,
            model=Queued(),
            messages=["X", "Y"] if fixed else messages,
            on_chunk=received.append,
            delays=(0,),
            budget=WaitBudget(verify_send=verify),
        )

    if moment == "before_send" and not fixed:
        asyncio.run(run())
        assert sent == [["Y"]] and len(received) == 1
    else:
        with pytest.raises(EvidenceChanged):
            asyncio.run(run())
        assert sent == ([] if moment == "before_send" else [["X", "Y"]])
        assert len(received) == (moment == "end")


@pytest.mark.parametrize("chunk", [None, "", "partial"])
def test_stream_outage_never_replays_the_request(monkeypatch, chunk):
    from langchain_core.messages import AIMessageChunk

    error = InternalServerError(
        "unavailable",
        response=httpx.Response(503, request=httpx.Request("POST", "https://example.invalid")),
        body=None,
    )
    received = []
    defer = AsyncMock()
    monkeypatch.setattr("app.core.bedrock_limiter.defer_retry", defer)
    sent = []

    class BrokenStream:
        async def astream(self, messages):
            sent.append(messages)
            if chunk is not None:
                yield AIMessageChunk(content=chunk)
            raise error

    with pytest.raises(InternalServerError):
        asyncio.run(
            gateway.stream(
                role=ModelRole.ANSWER,
                model=BrokenStream(),
                messages=["test"],
                on_chunk=received.append,
                delays=(0,),
            )
        )
    assert sent == [["test"]]
    assert [item.content for item in received] == ([] if chunk is None else [chunk])
    defer.assert_not_awaited()


def test_outage_after_throttle_cannot_reuse_the_previous_retry(monkeypatch):
    limited = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
    outage = ClientError({"Error": {"Code": "ServiceUnavailableException"}}, "Converse")
    invoke = AsyncMock(side_effect=[limited, outage, "unexpected"])
    defer = AsyncMock()
    monkeypatch.setattr("app.core.bedrock_limiter.defer_retry", defer)
    for index, expected in enumerate((limited, outage), start=1):
        with pytest.raises(ClientError) as exc:
            asyncio.run(
                gateway.invoke(
                    role=ModelRole.CHAT,
                    model=SimpleNamespace(ainvoke=invoke),
                    messages=["test"],
                    delays=(0, 0),
                )
            )
        assert exc.value is expected
        assert invoke.await_count == index
    defer.assert_not_awaited()


def test_notices_are_read_by_the_main_model_not_the_mail_model(monkeypatch):
    """알림의 내용을 받는 업체가 대화 모델과 같아야 한다."""
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    for choice in ("openai", "auto"):
        monkeypatch.setenv("HEARTS_MAIN_MODEL", choice)
        routes = ModelRoutes.load("openai")
        assert routes.select(ModelRole.NOTICE_READ) == OPENAI_MODEL_ID
        assert routes.uses_openai(ModelRole.NOTICE_READ)
        assert not routes.uses_openai(ModelRole.MAIL_CLASSIFY)
