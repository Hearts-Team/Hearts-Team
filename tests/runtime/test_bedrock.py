import asyncio
import base64
import json
import os
import sqlite3
import threading
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import boto3
import pytest
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.session import Session

from app.core import budget, throttling
from app.core.bedrock_limiter import (
    BedrockLimiter,
    BedrockQueueTimeout,
    EvidenceChanged,
    RequestTiming,
    WaitBudget,
    _Ticket,
    defer_retry,
    shared_limiter,
    wait_scope,
)
from app.core.config import BEDROCK_CONCURRENCY
from app.core.llm import create_bedrock_model
from app.runtime.demo import main

from .api_helpers import issue, local_client, shared_client, stream_result
from .run_helpers import Bank, new_scope


@pytest.fixture
def aws_client(monkeypatch):
    # LangChain의 도구 및 메시지 변환은 그대로 실행하고 AWS SDK 경계에서만 대체한다.
    client = Mock()
    client.meta.region_name = "ap-northeast-2"
    factory = Mock(return_value=client)
    monkeypatch.setattr(boto3.Session, "client", factory)
    for name in (
        "HEARTS_MAIN_MODEL",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_REGION",
        "BEDROCK_MODEL_ID",
        "BEDROCK_BROWSER_MODEL_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    return factory


@pytest.fixture
def sdk_session(monkeypatch):
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    return Session()


@pytest.fixture
def sdk_client(aws_client, sdk_session):
    client = sdk_session.create_client(
        "bedrock-runtime", region_name="ap-northeast-2", config=Config(signature_version=UNSIGNED)
    )
    aws_client.return_value = client
    return client


def response(block, stop_reason):
    return {
        "output": {"message": {"role": "assistant", "content": [block]}},
        "stopReason": stop_reason,
        "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "metrics": {"latencyMs": 1},
    }


def test_env_selects_main_bedrock_model_only(aws_client, monkeypatch):
    expected = "global.amazon.nova-2-lite-v1:0"
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.setenv("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")
    monkeypatch.setenv("BEDROCK_BROWSER_MODEL_ID", "apac.amazon.nova-lite-v1:0")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    converse = aws_client.return_value.converse
    converse.return_value = response({"text": "ok"}, "end_turn")
    with local_client() as web:
        info = web.get("/config").json()
        assert info["default_mode"] == "bedrock" and info["bedrock_model"] == expected
        start = web.post("/runs", json={"message": "테스트"}).json()
        assert start["mode"] == "bedrock"
        path = "/runs/" + start["run_id"]
        web.get(path + "/events")
        assert web.get(path).json()["status"] == "completed"
        assert converse.call_args.kwargs["modelId"] == expected
        assert create_bedrock_model(browser=True).model_id == "apac.amazon.nova-lite-v1:0"
        mock = web.post("/runs", json={"message": "월요일", "mode": "mock"}).json()
        assert mock["mode"] == "mock"
        assert converse.call_count == 1


def test_only_bedrock_demo_requires_project_id(aws_client, monkeypatch, capsys):
    monkeypatch.delenv("BEDROCK_PROJECT_ID")
    assert asyncio.run(main("화요일에 뭐 있어?")) == 0
    aws_client.assert_not_called()
    output = capsys.readouterr().out
    assert "오전 10시 팀 회의" in output
    assert "토큰 사용량" not in output

    assert asyncio.run(main("화요일에 뭐 있어?", bedrock=True)) == 1
    assert "BEDROCK_PROJECT_ID" in capsys.readouterr().err
    aws_client.assert_not_called()


def test_bedrock_defaults_and_overrides(aws_client, monkeypatch):
    model = create_bedrock_model()
    assert model.region_name == "ap-northeast-2"
    assert model.model_id == "global.amazon.ergo-1.0"
    assert model.max_tokens == 1024
    assert model.config.connect_timeout == 5
    assert model.config.read_timeout == 60
    assert model.config.retries["total_max_attempts"] == 1
    assert model.config.proxies == {}

    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("BEDROCK_MODEL_ID", "amazon.nova-lite-v1:0")
    model = create_bedrock_model()
    assert model.region_name == "us-east-1"
    assert model.model_id == "amazon.nova-lite-v1:0"
    assert create_bedrock_model(browser=True).model_id == "global.amazon.nova-2-lite-v1:0"
    monkeypatch.setenv("BEDROCK_BROWSER_MODEL_ID", "apac.amazon.nova-lite-v1:0")
    assert create_bedrock_model(browser=True).model_id == "apac.amazon.nova-lite-v1:0"
    assert create_bedrock_model().model_id == "amazon.nova-lite-v1:0"


def test_bedrock_sdk_sends_once_on_service_outage(aws_client, sdk_session, monkeypatch):
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid:8800")

    def unsigned_client(service_name, **kwargs):
        config = kwargs.get("config") or Config()
        return sdk_session.create_client(
            service_name,
            region_name="ap-northeast-2",
            config=config.merge(Config(signature_version=UNSIGNED)),
        )

    aws_client.side_effect = unsigned_client
    model = create_bedrock_model()
    assert model.client.meta.config.proxies == {}
    raw = Mock()
    raw.stream.return_value = [b"{}"]
    send = Mock(return_value=AWSResponse("https://example.invalid", 503, {}, raw))
    monkeypatch.setattr(model.client._endpoint.http_session, "send", send)
    with pytest.raises(ClientError) as error:
        model.client.converse(
            modelId=model.model_id, messages=[{"role": "user", "content": [{"text": "test"}]}]
        )
    assert error.value.response["ResponseMetadata"]["HTTPStatusCode"] == 503
    send.assert_called_once()


@pytest.mark.parametrize("rollover", ["before_send", "after_send"])
def test_bedrock_response_after_midnight_uses_send_day(
    sdk_client, budget_path, monkeypatch, rollover
):
    from app.core.quota import QuotaManager
    from app.core.usage import UsageTracker, using

    start = datetime(2030, 4, 1, 23, 59, 59, tzinfo=budget.KST)
    now = start
    monkeypatch.setattr(budget, "_now", lambda: now)
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    model = create_bedrock_model()

    class AcrossMidnight(QuotaManager):
        async def reserve(self, *args, **kwargs):
            nonlocal now
            prepared = await super().reserve(*args, **kwargs)
            if rollover == "before_send":
                now += timedelta(seconds=1)
            return prepared

    tracker = UsageTracker(quotas=AcrossMidnight())

    def finish(request):
        nonlocal now
        if rollover == "after_send":
            now += timedelta(seconds=1)
        raw = Mock()
        raw.stream.return_value = [json.dumps(response({"text": "ok"}, "end_turn")).encode()]
        return AWSResponse("https://example.invalid", 200, {}, raw)

    send = Mock(side_effect=finish)
    monkeypatch.setattr(sdk_client._endpoint.http_session, "send", send)
    with using(tracker):
        asyncio.run(model.ainvoke("synthetic"))
    send.assert_called_once()
    cost = round(tracker.summary().estimated_cost_usd * budget.NANO)
    assert cost > 0 and now.date() != start.date()
    with closing(sqlite3.connect(budget_path)) as db:
        spend = dict(db.execute("SELECT bucket, amount FROM spend"))
        assert spend[f"run:{tracker.run_id}"] == cost
        assert spend[f"daily:{start.date()}"] == (cost if rollover == "after_send" else 0)
        assert spend.get(f"daily:{now.date()}", 0) == (cost if rollover == "before_send" else 0)
        assert not db.execute("SELECT 1 FROM reservation_starts").fetchone()


@pytest.mark.parametrize("changed", [False, True])
def test_bedrock_rechecks_evidence_after_plan_lookup(sdk_client, budget_path, monkeypatch, changed):
    from app.core.quota import QuotaManager, QuotaSubject
    from app.core.usage import UsageTracker, using

    prepared = threading.Event()
    stale = threading.Event()

    class Plans:
        def current_generation(self, user):
            return 1

        def daily_limit_nano(self, user):
            if prepared.is_set() and changed:
                stale.set()
            return budget.NANO

    async def verify():
        if stale.is_set():
            raise EvidenceChanged

    model = create_bedrock_model()
    tracker = UsageTracker(
        quotas=QuotaManager(plans=Plans()), quota_subject=QuotaSubject.user(uuid4())
    )
    sdk_client.meta.events.register_first(
        "before-send.bedrock-runtime.Converse", lambda **kw: prepared.set()
    )
    raw = Mock()
    raw.stream.return_value = [json.dumps(response({"text": "ok"}, "end_turn")).encode()]
    send = Mock(return_value=AWSResponse("https://example.invalid", 200, {}, raw))
    monkeypatch.setattr(sdk_client._endpoint.http_session, "send", send)
    with using(tracker), wait_scope(WaitBudget(verify_send=verify)):
        if changed:
            with pytest.raises(EvidenceChanged):
                asyncio.run(model.ainvoke("synthetic"))
            assert tracker.summary() is None
        else:
            asyncio.run(model.ainvoke("synthetic"))
            assert tracker.summary().total_requests == 1
    assert prepared.is_set() and send.call_count == int(not changed)
    with closing(sqlite3.connect(budget_path)) as db:
        assert not db.execute("SELECT 1 FROM open_reservations").fetchone()
        assert bool(db.execute("SELECT 1 FROM spend WHERE amount > 0").fetchone()) != changed


@pytest.mark.parametrize("operation", ["Converse", "ConverseStream"])
def test_bedrock_rechecks_limit_in_sdk_thread(
    sdk_client, budget_path, monkeypatch, run_logs, operation
):
    from app.core.usage import UsageTracker, using

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    private = "synthetic-bedrock-unsent"
    model = create_bedrock_model()
    tracker = UsageTracker()
    prepared = []

    def lower_limit(request, **kwargs):
        # SDK 스레드에서 요청 조립이 끝난 뒤, Gateway의 마지막 검사 직전에 한도를 낮춘다.
        assert private.encode() in request.body
        with closing(sqlite3.connect(budget_path)) as db:
            ((amount,),) = db.execute("SELECT amount FROM open_reservations")
            prepared.append(amount)
        monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "0")

    sdk_client.meta.events.register_first(f"before-send.bedrock-runtime.{operation}", lower_limit)
    send = Mock(side_effect=AssertionError("한도 하향 뒤 HTTP 전송"))
    monkeypatch.setattr(sdk_client._endpoint.http_session, "send", send)

    async def scenario():
        if operation == "Converse":
            await model.ainvoke(private)
        else:
            await anext(model.astream(private))

    with using(tracker), pytest.raises(budget.BudgetExceeded):
        asyncio.run(scenario())
    assert len(prepared) == 1 and prepared[0] > 0
    send.assert_not_called()
    assert tracker.summary() is None
    with closing(sqlite3.connect(budget_path)) as db:
        assert not db.execute("SELECT 1 FROM open_reservations").fetchone()
        assert not db.execute("SELECT 1 FROM daily_holds WHERE amount <> 0").fetchone()
        assert not db.execute("SELECT 1 FROM spend WHERE amount <> 0").fetchone()
    events = run_logs()
    (attempt,) = [e for e in events if e["stage"] == "llm"]
    assert attempt["status"] == "deferred" and attempt["attempt"] == 0
    assert attempt["cost_nano_usd"] == 0
    assert private not in str(events) and private.encode() not in budget_path.read_bytes()


def test_bedrock_cancel_before_send_blocks_late_http(
    sdk_client, budget_path, monkeypatch, run_logs
):
    from app.core.key_usage import UsageLedger
    from app.core.usage import UsageTracker, using

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    model = create_bedrock_model()
    tracker = UsageTracker()
    send = Mock(side_effect=AssertionError("취소 반환 뒤 HTTP 전송"))
    monkeypatch.setattr(sdk_client._endpoint.http_session, "send", send)

    async def scenario():
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        resume, resumed = threading.Event(), threading.Event()

        def pause(**kwargs):
            loop.call_soon_threadsafe(ready.set)
            assert resume.wait(6)
            resumed.set()

        sdk_client.meta.events.register_first("before-send.bedrock-runtime.Converse", pause)
        call = asyncio.create_task(model.ainvoke("synthetic-cancel"))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            call.cancel()
            await asyncio.wait({call}, timeout=3)
            assert call.cancelled() and not resumed.is_set()
        finally:
            resume.set()
        # 유일한 자리를 다시 얻기까지 기다려 SDK 스레드의 후속 훅과 정리가 끝났는지 본다.
        async with asyncio.timeout(3), shared_limiter().request("other"):
            assert resumed.is_set()

    with closing(UsageLedger()) as meter, using(tracker):
        tracker.meter = meter, uuid4()
        asyncio.run(scenario())
        assert meter.report(2)[0].total.requests == 0
    send.assert_not_called()
    assert tracker.summary() is None
    with closing(sqlite3.connect(budget_path)) as db:
        assert not db.execute("SELECT 1 FROM open_reservations").fetchone()
        assert not db.execute("SELECT 1 FROM reservation_starts").fetchone()
        assert not db.execute("SELECT 1 FROM daily_holds WHERE amount <> 0").fetchone()
        assert not db.execute("SELECT 1 FROM spend WHERE amount <> 0").fetchone()
    (attempt,) = [e for e in run_logs() if e["stage"] == "llm"]
    assert attempt["status"] == "cancelled" and attempt["attempt"] == 0
    assert attempt["cost_nano_usd"] == 0


@asynccontextmanager
async def occupy_slots(limiter, count):
    async with AsyncExitStack() as stack:
        for _ in range(count):
            await stack.enter_async_context(limiter.request("other"))
        yield


def test_chat_browser_and_open_stream_share_eight_slots_even_after_cancellation(aws_client):
    async def scenario():
        limiter = shared_limiter()
        limiter.timeout = 0.05
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        finish = threading.Event()

        def converse(**kwargs):
            loop.call_soon_threadsafe(started.set)
            assert finish.wait(3)
            return response({"text": "ok"}, "end_turn")

        client = aws_client.return_value
        client.converse.side_effect = converse
        client.converse_stream.return_value = {
            "stream": iter(
                [
                    {"messageStart": {"role": "assistant"}},
                    {"messageStop": {"stopReason": "end_turn"}},
                ]
            )
        }
        stream = create_bedrock_model().astream("voice")
        await anext(stream)
        browser = asyncio.create_task(create_bedrock_model(browser=True).ainvoke("plan"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            browser.cancel()
            with pytest.raises(asyncio.CancelledError):
                await browser
            # 기본 설정에서 같은 모델 요청 6건이 시작 간격 없이 남은 자리를 채운다.
            async with occupy_slots(limiter, 6):
                with pytest.raises(BedrockQueueTimeout):
                    await create_bedrock_model().ainvoke("chat")
                client.converse.assert_called_once()
        finally:
            finish.set()
        async for _ in stream:
            pass
        assert (await create_bedrock_model().ainvoke("chat")).text == "ok"

    asyncio.run(scenario())


def test_another_loop_does_not_reset_occupied_model_slots():
    async def other_loop():
        async with shared_limiter().request("other") as wait:
            await wait(asyncio.sleep(0))

    async def scenario():
        async with occupy_slots(shared_limiter(), BEDROCK_CONCURRENCY):
            await asyncio.to_thread(asyncio.run, other_loop())
            with wait_scope(WaitBudget(limit=0.03)), pytest.raises(BedrockQueueTimeout):
                async with shared_limiter().request("chat"):
                    pytest.fail("다른 루프를 거쳐도 기존 호출이 끝나기 전에는 자리가 나지 않는다.")

    asyncio.run(scenario())


def test_model_rate_is_independent_and_spreads_waiters():
    async def scenario():
        limiter = BedrockLimiter(interval=0.02)
        order = []

        async def record(model_id):
            async with limiter.request(model_id):
                order.append(model_id)
                return asyncio.get_running_loop().time()

        first, second, third, _ = await asyncio.gather(
            record("a"), record("a"), record("a"), record("b")
        )
        assert order == ["a", "b", "a", "a"]
        assert min(second - first, third - second) >= 0.019

    asyncio.run(scenario())


def test_429_retry_after_applies_to_other_clients_for_only_that_model(aws_client, monkeypatch):
    # Retry-After의 대기가 기본 재시도 지연보다 길어도 새 모델 객체에서 공유한다.
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0,))
    client = aws_client.return_value
    client.converse.side_effect = [
        ClientError(
            {"ResponseMetadata": {"HTTPStatusCode": 429, "HTTPHeaders": {"retry-after": "5"}}},
            "Converse",
        ),
        response({"text": "ok"}, "end_turn"),
    ]

    async def scenario():
        limiter = shared_limiter()
        limiter.interval = 0
        limiter.timeout = 0.05
        chat = create_bedrock_model()
        async with limiter.request("other"):
            with pytest.raises(ClientError):
                await chat.ainvoke("chat")
            with pytest.raises(BedrockQueueTimeout):
                await anext(create_bedrock_model().astream("voice"))
            client.converse_stream.assert_not_called()
            assert (await create_bedrock_model(browser=True).ainvoke("plan")).text == "ok"

    asyncio.run(scenario())


def test_parallel_rejections_raise_backoff_once_per_round():
    async def scenario():
        limiter = BedrockLimiter()
        model = limiter._models["chat"]
        loop = asyncio.get_running_loop()

        async def reject(barrier):
            await barrier.wait()
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse")

        async def send(barrier):
            with pytest.raises(ClientError):
                async with limiter.request("chat") as wait:
                    await wait(reject(barrier))

        for step in (1, 2):
            barrier = asyncio.Barrier(5)
            async with limiter.request("chat") as late:
                await asyncio.gather(*(send(barrier) for _ in range(5)))
                until = model.cooldown_until
                # 대기 시작 이전에 보낸 요청의 늦은 성공은 단계를 초기화하지 않는다.
                await late(asyncio.sleep(0))
            assert model.failures == step
            assert model.cooldown_until == until
            assert 0 < until - loop.time() <= step
            model.cooldown_until = loop.time()  # 대기 종료

        async with limiter.request("chat") as wait:
            await wait(asyncio.sleep(0))
        assert model.failures == 0

    asyncio.run(scenario())


def test_stream_cleanup_cannot_erase_late_throttling(monkeypatch):
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)

    async def scenario():
        limiter = BedrockLimiter(interval=0, timeout=1)
        started, finish = asyncio.Event(), asyncio.Event()

        async def chunks():
            started.set()
            await finish.wait()
            metadata = {"HTTPStatusCode": 429, "HTTPHeaders": {"retry-after": "5"}}
            raise ClientError({"ResponseMetadata": metadata}, "Converse")
            yield

        async def read():
            stream = chunks()
            async with limiter.request("chat") as wait:
                await wait(anext(stream), stream=stream)

        job = asyncio.create_task(read())
        await asyncio.wait_for(started.wait(), 1)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        finish.set()
        async with limiter.request("other") as wait:
            assert await wait(asyncio.sleep(0, result="ok")) == "ok"
        limiter.timeout = 0.05
        with pytest.raises(BedrockQueueTimeout):
            async with limiter.request("chat"):
                pytest.fail("뒤늦은 429를 무시하고 같은 모델에 다시 보냈습니다.")

    asyncio.run(scenario())


def test_late_rejection_only_extends_an_explicit_retry_after():
    async def scenario():
        limiter = BedrockLimiter()
        model = limiter._models["chat"]

        async def reject(after):
            metadata = {"HTTPStatusCode": 429, "HTTPHeaders": {"Retry-After": after}}
            raise ClientError({"ResponseMetadata": metadata}, "Converse")

        with pytest.raises(ClientError):
            async with limiter.request("chat") as late:
                with pytest.raises(ClientError):
                    async with limiter.request("chat") as first:
                        await first(reject("1"))
                await late(reject("5"))
        assert model.failures == 1
        assert model.cooldown_until - model.last_finish == pytest.approx(5)

    asyncio.run(scenario())


def test_retry_jitter_moves_with_the_shared_deadline_without_resampling():
    async def scenario():
        limiter = BedrockLimiter()
        model = limiter._models["chat"]
        model.cooldown_until = asyncio.get_running_loop().time() + 4

        async def submit(jitter):
            with wait_scope(WaitBudget(sent=1, limit=10)):
                await defer_retry(1, jitter=jitter, fallback=asyncio.sleep)
                async with limiter.request("chat"):
                    pytest.fail("전송 전에 한도가 끝나야 함")

        tasks = [asyncio.create_task(submit(j)) for j in (0.1, 0.4, 0.8)]
        await asyncio.sleep(0)
        for _ in range(2):
            offsets = [t.ready_at - model.cooldown_until for t in limiter._pending]
            assert offsets == pytest.approx([0.1, 0.4, 0.8])
            model.cooldown_until += 1
            limiter._changed.set()
            await asyncio.sleep(0)
        # 공용 대기는 한도 안이지만 분산 시간까지 더하면 전송이 불가능하다.
        model.cooldown_until = min(t.deadline for t in limiter._pending) - 0.01
        limiter._changed.set()
        for task in tasks:
            with pytest.raises(BedrockQueueTimeout):
                await task
        assert not limiter._pending and limiter._active == 0

    asyncio.run(scenario())


def test_timing_splits_overlapping_waits_and_restores_old_snapshots():
    from app.core.usage import UsageTracker

    tracker = UsageTracker()
    timing = tracker.timing
    timing.observed = True
    timing.record_wait(0, 3, cooldown=8, retry=8.5)
    timing.record_wait(3, 9, cooldown=8, retry=8.5)
    timing.record_wait(9, 10, cooldown=7, retry=11)
    summary = tracker.timing_summary()
    assert summary.shared_wait_ms == 8000
    assert summary.retry_wait_ms == 1500
    assert summary.queue_wait_ms == 500
    assert summary.sdk_response_ms == 0
    saved = tracker.snapshot()
    assert UsageTracker(saved).timing_summary() == summary
    del saved["timing"]
    assert UsageTracker(saved).timing_summary() is None


def test_cancelled_slot_wait_only_counts_time_spent_waiting():
    async def scenario():
        limiter = BedrockLimiter()
        timing = RequestTiming()

        async def queued():
            async with limiter.request("chat", timing=timing):
                pytest.fail("취소한 요청이 전송됨")

        async with occupy_slots(limiter, BEDROCK_CONCURRENCY):
            task = asyncio.create_task(queued())
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert timing.queue_wait > 0
        assert timing.shared_wait == timing.retry_wait == timing.sdk_response == 0
        assert not limiter._pending

    asyncio.run(scenario())


def test_waiter_rechecks_cooldown_after_getting_a_slot():
    async def rejected():
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "ConverseStream")

    async def scenario():
        limiter = BedrockLimiter(interval=0, timeout=0.05)

        async def queued():
            async with limiter.request("a"):
                pytest.fail("앞선 호출의 429 이후 대기 없이 시작함")

        async with occupy_slots(limiter, BEDROCK_CONCURRENCY - 1):
            with pytest.raises(ClientError):
                async with limiter.request("a") as wait:
                    waiter = asyncio.create_task(queued())
                    await asyncio.sleep(0)
                    assert not waiter.done()
                    await wait(rejected())
            # 대기 중인 a가 429 대기 시간 동안 자리를 점유하지 않는다.
            await asyncio.sleep(0)
            async with limiter.request("c"):
                with pytest.raises(BedrockQueueTimeout):
                    await waiter

    asyncio.run(scenario())


def test_only_the_oldest_ready_model_can_pass_its_retry_with_a_first_send():
    limiter = BedrockLimiter()
    chat, other = limiter._models["chat"], limiter._models["other"]
    retry = _Ticket(chat, retry=True, retry_at=0, deadline=5, jitter=0)
    first = _Ticket(chat, retry=False, retry_at=0, deadline=4, jitter=0)
    limiter._pending.extend(
        [
            _Ticket(other, retry=True, retry_at=1, deadline=6, jitter=4),
            retry,
            _Ticket(other, retry=False, retry_at=0, deadline=6, jitter=0),
            _Ticket(chat, retry=False, retry_at=0, deadline=3, jitter=0),
            first,
        ]
    )

    # 두 모델의 상태가 같아도 다른 모델의 첫 전송은 앞지를 수 없다.
    assert limiter._next(3) is first
    assert limiter._next(4) is retry


def test_first_sends_pass_retries_but_a_ready_retry_gets_every_fifth_turn():
    async def scenario():
        limiter = BedrockLimiter(interval=0, timeout=1)
        order = []

        async def submit(name, retry=False):
            with wait_scope(WaitBudget(sent=int(retry))):
                async with limiter.request("chat"):
                    order.append(name)

        async with occupy_slots(limiter, BEDROCK_CONCURRENCY):
            tasks = [asyncio.create_task(submit("retry", retry=True))]
            tasks += [asyncio.create_task(submit(i)) for i in range(7)]
            await asyncio.sleep(0)
            tasks[1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[1]
            assert not order
        await asyncio.gather(tasks[0], *tasks[2:])
        assert order == [1, 2, 3, 4, "retry", 5, 6]
        assert not limiter._pending

    asyncio.run(scenario())


def test_five_callers_share_cooldown_without_replaying_the_first(monkeypatch):
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0.03,))
    order = []
    throttled = ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse")

    async def scenario():
        limiter = BedrockLimiter(interval=0.01, timeout=2)

        async def send(user):
            order.append(user)
            if len(order) == 1:
                raise throttled
            until = limiter._models["chat"].cooldown_until
            assert 0 < until <= asyncio.get_running_loop().time()
            return user

        async def call(user):
            async with limiter.request("chat") as start:
                return await start(send(user))

        return await asyncio.gather(
            *(
                throttling.retry_throttled(lambda user=user: call(user), (0.01,))
                for user in range(5)
            ),
            return_exceptions=True,
        )

    assert asyncio.run(scenario()) == [throttled, 1, 2, 3, 4]
    assert order == [0, 1, 2, 3, 4]


def test_idle_resets_backoff_but_not_an_unexpired_retry_after():
    async def rejected():
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")

    async def scenario():
        limiter = BedrockLimiter(interval=0)
        model = limiter._models["chat"]
        loop = asyncio.get_running_loop()
        model.failures = 4
        model.last_finish = loop.time() - 61
        model.cooldown_until = loop.time() + 60
        with pytest.raises(BedrockQueueTimeout):
            async with limiter.request("chat"):
                pytest.fail("Retry-After가 남아 있음")
        model.cooldown_until = loop.time() - 1
        with pytest.raises(ClientError):
            async with limiter.request("chat") as wait:
                await wait(rejected())
        assert model.failures == 1
        assert model.cooldown_until - model.last_finish == pytest.approx(1)

    asyncio.run(scenario())


def test_independent_call_uses_remaining_budget_during_shared_cooldown():
    async def scenario():
        limiter = BedrockLimiter(interval=0, timeout=2)
        first, other = WaitBudget(), WaitBudget(waited=1.5)
        send = AsyncMock(
            side_effect=ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse")
        )

        async def call():
            async with limiter.request("chat") as start:
                return await start(send())

        with pytest.raises(ClientError) as error:
            await throttling.retry_throttled(call, (0.01,), budget=first)
        assert error.value is send.side_effect
        assert first.sent == 1 and first.retry_at == first.retry_jitter == 0
        # 다른 판단의 남은 0.5초로는 공용 대기 1초를 감당할 수 없다.
        with pytest.raises(BedrockQueueTimeout):
            await throttling.retry_throttled(call, (0.01,), budget=other)
        assert other.sent == 0 and not limiter._pending
        send.assert_awaited_once()

    asyncio.run(scenario())


def test_long_retry_after_distinguishes_throttling_from_zero_sends_in_sse(aws_client, run_logs):
    converse = aws_client.return_value.converse
    converse.side_effect = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 429, "HTTPHeaders": {"Retry-After": "120"}}},
        "Converse",
    )
    with local_client() as web:
        for code in ("BEDROCK_THROTTLED", "QUEUE_TIMEOUT"):
            run = web.post("/runs", json={"mode": "bedrock", "message": "테스트"}).json()
            path = "/runs/" + run["run_id"]
            raw = web.get(path + "/events").text
            result = web.get(path).json()
            summary = result["summary"]
            assert result["status"] == "failed"
            assert summary["failure_code"] == code
            assert stream_result(raw)["summary"]["failure_code"] == code
            if code == "QUEUE_TIMEOUT":
                assert summary.get("bedrock") is None
                assert summary["bedrock_timing"]["sdk_response_ms"] == 0
            else:
                assert summary["bedrock"]["total_requests"] == 1
                assert summary["bedrock"]["retries"] == 0
                assert summary["bedrock"].get("estimated_cost_usd") is None
                assert summary["bedrock_timing"]["sdk_response_ms"] > 0
                assert summary["bedrock_timing"]["retry_wait_ms"] == 0
    converse.assert_called_once()
    attempts = [e for e in run_logs() if e["stage"] == "llm"]
    assert attempts[0].get("cost_nano_usd") is None
    assert [(e["attempt"], e["status"], e["error_code"]) for e in attempts] == [
        (1, "throttled", "BEDROCK_THROTTLED"),
        (0, "queue_timeout", "QUEUE_TIMEOUT"),
    ]


def test_usage_survives_approval_restore_without_recounting(aws_client, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
    from uuid import uuid4

    from app.contracts import ApprovalStatus
    from app.runtime import checkpoint, runs

    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    call = {"toolUse": {"toolUseId": "p1", "name": "pay", "input": {"amount": 3}}}
    aws_client.return_value.converse.side_effect = [
        response(call, "tool_use"),
        response({"text": "ok"}, "end_turn"),
    ]

    async def scenario():
        storage = checkpoint.memory_storage()
        scope = new_scope()
        subject = uuid4()
        run = runs.Run("test", "bedrock", scope, storage=storage, usage_key_id=subject)
        await run.worker
        assert run.waiting
        assert storage.usage.report(1, subject)[0].total.requests == 1
        await run.suspend()
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
        restored = (await runs.restore_runs(storage, None))[run.id]
        assert restored.decide(ApprovalStatus.APPROVED)
        await restored.worker
        assert len(bank.sent) == 1
        usage = restored.view().summary.bedrock
        assert usage.total_requests == usage.agent_calls == 2
        assert (usage.input_tokens, usage.output_tokens) == (20, 10)
        assert usage.estimated_cost_usd == 0.00005
        metered = storage.usage.report(1, subject)[0].total
        assert metered.requests == 2 and metered.total_tokens == 30
        assert metered.estimated_cost_usd == usage.estimated_cost_usd
        storage.usage.close()
        assert [c.kwargs["modelId"] for c in aws_client.return_value.converse.call_args_list] == [
            "global.amazon.ergo-1.0",
            "global.amazon.ergo-1.0",
        ]

    asyncio.run(scenario())


def test_concurrent_runs_isolate_usage_and_unknown_prices(aws_client, monkeypatch):
    from app.runtime import runs

    monkeypatch.setenv("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")
    aws_client.return_value.converse.side_effect = lambda **kw: response({"text": "ok"}, "end_turn")

    async def scenario():
        shared_limiter().interval = 0
        scope = new_scope()
        batch = [runs.Run("test", "bedrock", scope) for _ in range(2)]
        await asyncio.gather(*(run.worker for run in batch))
        for run in batch:
            usage = run.view().summary.bedrock
            assert usage.total_requests == usage.agent_calls == 1
            assert (usage.input_tokens, usage.output_tokens) == (10, 5)
            assert usage.estimated_cost_usd is usage.models[0].estimated_cost_usd is None
            assert usage.standard_cost_usd is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("model", "cost"),
    [
        ("global.amazon.ergo-1.0", 0.00002762),
        ("global.amazon.nova-2-lite-v1:0", 0.00001876),
        ("apac.amazon.nova-lite-v1:0", None),
    ],
)
def test_converse_input_includes_reads_and_writes_once(aws_client, model, cost):
    from app.core.usage import UsageTracker, using

    reply = response({"text": "ok"}, "end_turn")
    reply["usage"].update(cacheReadInputTokens=4, cacheWriteInputTokens=2, totalTokens=21)
    if "nova" in model:
        reply["usage"]["cacheDetails"] = [{"ttl": "5m", "inputTokens": 2}]
    aws_client.return_value.converse.return_value = reply
    tracker = UsageTracker()
    with using(tracker):
        asyncio.run(create_bedrock_model(model_id=model).ainvoke("테스트"))
    usage = tracker.summary()
    assert (usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens) == (16, 4, 2)
    assert usage.estimated_cost_usd == cost
    if cost is None:
        assert usage.cache_savings_usd is None


def test_missing_usage_never_shows_partial_total_or_cost():
    from app.core.usage import UsageTracker, active_usage, model_step, track_request

    tracker = UsageTracker()
    token = active_usage.set(tracker)
    try:
        with model_step(), track_request("ap-northeast-2", "global.amazon.ergo-1.0") as call:
            call.observe(Mock(usage_metadata={"input_tokens": 10, "output_tokens": 5}))
        with (
            pytest.raises(ClientError),
            model_step(browser=True),
            track_request("ap-northeast-2", "global.amazon.ergo-1.0") as call,
        ):
            call.observe(Mock(usage_metadata=None))
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "ConverseStream")
    finally:
        active_usage.reset(token)
    usage = tracker.summary()
    assert len(usage.models) == 1 and usage.models[0].requests == 2
    assert usage.input_tokens is usage.output_tokens is usage.estimated_cost_usd is None
    assert usage.standard_cost_usd is None


def test_run_reports_only_the_browser_retry_in_sse_and_result(aws_client, monkeypatch, caplog):
    from app.interaction.computer_use import transport
    from tools.log_usage import aggregate

    caplog.set_level("INFO", logger="uvicorn.error.hearts")

    # 브라우저가 자체적으로 재시도할 때도 앞선 429의 사용량은 확인되지 않은 채 남는다.
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0.1,))

    def tool(name, **args):
        block = {"toolUse": {"toolUseId": name, "name": name, "input": args}}
        return response(block, "tool_use")

    async def worker(reader, writer):
        await reader.readline()
        page = dict(
            title="test",
            text="data",
            url="https://example.com",
            links=["a", "b"],
            at_end=False,
            jpeg="",
        )
        writer.write(json.dumps(page).encode() + b"\n")
        await writer.drain()
        await reader.read()
        writer.close()

    async def start():
        return await asyncio.start_unix_server(worker, transport.SOCKET_DIR / "worker.sock")

    client = aws_client.return_value
    client.converse.side_effect = [
        tool("browser_use", target="https://example.com"),
        ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse"),
        tool("NextStep", action="done"),
        response({"text": "ok"}, "end_turn"),
    ]
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    with TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setattr(transport, "SOCKET_DIR", Path(tmp))
        with local_client() as web:
            server = web.portal.call(start)
            try:
                run = web.post(
                    "/runs", json={"mode": "bedrock", "message": "https://example.com 확인"}
                ).json()
                path = "/runs/" + run["run_id"]
                raw = web.get(path + "/events").text
                result = web.get(path).json()
            finally:
                web.portal.call(server.close)
    assert result["status"] == "completed"
    summary = result["summary"]
    assert (summary["model_calls"], summary["tool_calls"]) == (2, 1)
    usage = summary["bedrock"]
    streamed = stream_result(raw)["summary"]
    assert streamed["bedrock"] == usage
    timing = summary["bedrock_timing"]
    assert streamed["bedrock_timing"] == timing
    assert timing["shared_wait_ms"] > 0
    assert timing["retry_wait_ms"] > 0
    assert timing["sdk_response_ms"] > 0
    assert sum(timing.values()) <= summary["duration_ms"] + 0.01
    assert (usage["agent_calls"], usage["browser_calls"], usage["retries"]) == (2, 1, 1)
    assert usage["total_requests"] == client.converse.call_count == 4
    assert [(row["role"], row["requests"], row["retries"]) for row in usage["roles"]] == [
        ("agent", 2, 0),
        ("browser_plan", 2, 1),
    ]
    assert usage["input_tokens"] is usage["output_tokens"] is usage["estimated_cost_usd"] is None
    assert (usage["roles"][0]["input_tokens"], usage["roles"][0]["output_tokens"]) == (20, 10)
    lines = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error.hearts.events"]
    events = [json.loads(line) for line in lines]
    tool_id = next(e["call_id"] for e in events if e["stage"] == "tool")
    phases = [e for e in events if e["stage"] in {"plan", "action", "verify"}]
    assert [e["stage"] for e in phases if e["status"] == "completed"] == [
        "plan",
        "action",
        "verify",
        "plan",
    ]
    assert all(e["parent_call_id"] == tool_id for e in phases)
    browser = [e for e in events if e.get("role") == "browser_plan"]
    assert [e["attempt"] for e in browser] == [1, 2]
    assert browser[0]["call_id"] == browser[1]["call_id"]
    assert "cost_nano_usd" not in browser[0] and browser[1]["cost_nano_usd"] == 18_400
    plans = {e["call_id"] for e in phases if e["stage"] == "plan"}
    assert {e["parent_call_id"] for e in browser} <= plans
    (metrics,) = [
        json.loads(r.getMessage())
        for r in caplog.records
        if r.name == "uvicorn.error.hearts.browser"
    ]
    assert metrics["parent_call_id"] == tool_id and metrics["run_id"] == run["run_id"]
    assert "example.com" not in "".join(lines)
    (totals,) = aggregate(lines)
    assert totals["requests_by_role"] == {"agent": 2, "browser_plan": 2}
    assert totals["requests"] == client.converse.call_count
    assert totals["missing_usage"] == totals["missing_cost"] == 1
    for field in ("retries", "input_tokens", "output_tokens", "estimated_cost_usd"):
        assert totals[field] == usage[field]
    assert [(m["model_id"], m["requests"], m["estimated_cost_usd"]) for m in usage["models"]] == [
        ("global.amazon.ergo-1.0", 2, 0.00005),
        ("global.amazon.nova-2-lite-v1:0", 2, None),
    ]


@pytest.mark.parametrize("form", [False, True])
def test_nova_planner_serializes_one_tool(sdk_client, form):
    from app.interaction.computer_use.agent import Planner
    from app.runtime.runs import build_browser_model, build_model

    requests = []

    name = "NextPlan" if form else "NextStep"
    first = dict(action="fill", index=0, value="연필") if form else dict(action="follow", index=0)

    def capture(params, **kwargs):
        requests.append(params)
        step = {
            "toolUseId": "call-1",
            "name": name,
            "input": {"actions": [first, dict(action="check", index=1, value="on")]}
            if form
            else first,
        }
        return AWSResponse(params["url"], 200, {}, None), response({"toolUse": step}, "tool_use")

    sdk_client.meta.events.register("before-call.bedrock-runtime.Converse", capture)
    planner = Planner(build_browser_model, "example.com에서 연필 찾아줘. 재고 있는 것만")
    page = dict(
        url="https://example.com/?secret=redacted",
        title="Shop",
        text="상품",
        links=["상품"],
        revision=1,
    )
    if form:
        page.update(
            state="ready",
            form=dict(fill=0, check=1, click=2),
            controls=[
                dict(role="searchbox", name="검색", action="fill", filled=False),
                dict(role="checkbox", name="재고 있음", action="check", checked=False),
                dict(role="button", name="검색"),
            ],
        )
    assert asyncio.run(planner.choose(page, [], "open")) == {**first, "revision": 1}
    assert bool(planner.pending) is form
    (request,) = requests
    assert "global.amazon.nova-2-lite-v1" in request["url"]
    body = json.loads(request["body"])
    assert "redacted" not in str(body)
    assert body["projectIdentifier"] == "proj_test"
    assert body["inferenceConfig"]["maxTokens"] == 1024
    assert body["inferenceConfig"]["temperature"] == 0
    assert body["toolConfig"]["toolChoice"] == {"tool": {"name": name}}
    (spec,) = body["toolConfig"]["tools"]
    assert spec["toolSpec"]["name"] == name
    schema = spec["toolSpec"]["inputSchema"]["json"]
    assert set(schema) == {"type", "required", "properties"}
    if form:
        actions = schema["properties"]["actions"]
        assert actions["type"] == "array" and actions["items"]["required"] == [
            "answer",
            "action",
        ]
        assert "click" not in actions["items"]["properties"]["action"]["enum"]
    assert build_model("bedrock").model_id == "global.amazon.ergo-1.0"


def test_mobile_planning_uses_server_bedrock_route(proxy, engine, sdk_client, monkeypatch):
    monkeypatch.setenv("HEARTS_IPHONE_USE", "1")
    from app.runtime import mobile

    scene = json.loads((Path(__file__).parents[2] / "examples/mobile-use.json").read_text())
    scene["first"]["screen"]["elements"][0]["id"] = "local-item"
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(mobile, "WAIT_SECONDS", 5)
    requests = []

    def capture(params, **kwargs):
        requests.append(params)
        choice = {
            "toolUseId": "call-1",
            "name": "Choice",
            "input": dict(op="tap", target="1", direction="", text="", message=""),
        }
        return AWSResponse(params["url"], 200, {}, None), response({"toolUse": choice}, "tool_use")

    sdk_client.meta.events.register("before-call.bedrock-runtime.Converse", capture)
    with shared_client(proxy) as client:
        headers = {"X-API-Key": issue(client)["api_key"], "X-Mobile-Token": str(uuid4())}
        run = (
            client.post("/api/runs", headers=headers, json=scene["start"]).raise_for_status().json()
        )
        assert run["mode"] == "bedrock"
        path = "/api/runs/" + run["run_id"]
        reply = (
            client.post(path + "/mobile", headers=headers, json=scene["first"])
            .raise_for_status()
            .json()
        )
        assert reply.get("target") == "local-item"
        client.post(path + "/cancel", headers=headers, json={}).raise_for_status()
    (request,) = requests
    assert "global.amazon.nova-2-lite-v1" in request["url"]
    body = json.loads(request["body"])
    assert body["projectIdentifier"] == "proj_test"
    (spec,) = body["toolConfig"]["tools"]
    assert spec["toolSpec"]["name"] == "Choice"
    for private in ("local-item", "shop.example", *headers.values()):
        assert private not in str(body)


@pytest.mark.parametrize("project_id", ["hearts-dev", "proj_"])
def test_invalid_project_stops_before_aws(aws_client, monkeypatch, capsys, project_id):
    monkeypatch.setenv("BEDROCK_PROJECT_ID", project_id)
    assert asyncio.run(main("화요일에 뭐 있어?", bedrock=True)) == 1
    aws_client.assert_not_called()
    assert "BEDROCK_PROJECT_ID" in capsys.readouterr().err


def test_bedrock_tool_round_trip(sdk_client, monkeypatch, capsys):
    # 실제 SDK가 직렬화한 요청 본문을 검사하고 네트워크 전송 직전에 가상 응답을 반환한다.
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "  proj_roundtrip  ")
    requests = []
    tool_use = {"toolUseId": "call-1", "name": "get_schedule", "input": {"day": "화요일"}}
    replies = iter(
        [
            response({"toolUse": tool_use}, "tool_use"),
            response({"text": "화요일 오전 10시에 팀 회의가 있습니다."}, "end_turn"),
        ]
    )

    def capture_request(params, **kwargs):
        assert "global.amazon.ergo-1.0" in params["url"]
        requests.append(json.loads(params["body"]))
        return AWSResponse(params["url"], 200, {}, None), next(replies)

    usage = []

    def capture_usage(parsed, **kwargs):
        # 변환 후에는 원본 응답에 usage가 남아 있지 않을 수 있다.
        usage.append(parsed["usage"].copy())

    sdk_client.meta.events.register("before-call.bedrock-runtime.Converse", capture_request)
    sdk_client.meta.events.register("after-call.bedrock-runtime.Converse", capture_usage)

    assert asyncio.run(main("화요일에 뭐 있어?", bedrock=True)) == 0
    first, second = requests
    assert first["projectIdentifier"] == second["projectIdentifier"] == "proj_roundtrip"
    assert first["inferenceConfig"]["maxTokens"] == second["inferenceConfig"]["maxTokens"] == 1024
    assert first["toolConfig"]["tools"][0]["toolSpec"]["name"] == "get_schedule"
    result = second["messages"][-1]["content"][0]["toolResult"]
    assert result["toolUseId"] == "call-1"
    assert result["content"] == [{"text": "오전 10시 팀 회의"}]
    output = capsys.readouterr().out
    assert "[completed] 화요일 오전 10시" in output
    assert len(usage) == 2
    inputs = sum(call["inputTokens"] for call in usage)
    outputs = sum(call["outputTokens"] for call in usage)
    total = sum(call["totalTokens"] for call in usage)
    assert f"입력 {inputs} / 출력 {outputs} / 합계 {total}" in output


def test_bedrock_denied_does_not_fall_back_or_print_error_body(aws_client, capsys, caplog):
    aws_client.return_value.converse.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "private-detail"}}, "Converse"
    )
    assert asyncio.run(main("화요일에 뭐 있어?", bedrock=True)) == 1
    aws_client.return_value.converse.assert_called_once()
    out, err = capsys.readouterr()
    assert "[failed]" in out
    assert "토큰 사용량  확인 불가" in out
    assert "private-detail" not in out + err + caplog.text


def test_bedrock_truncated_reply_is_not_completed(aws_client, capsys):
    aws_client.return_value.converse.return_value = response({"text": "미완성 답변"}, "max_tokens")
    assert asyncio.run(main("화요일에 뭐 있어?", bedrock=True)) == 1
    output = capsys.readouterr().out
    assert "[failed]" in output
    assert "미완성 답변" not in output


@pytest.mark.parametrize(
    ("busy", "stop_reason"),
    [(None, "end_turn"), (None, "max_tokens"), ("Converse", None), ("ConverseStream", None)],
)
def test_voice_uses_v4_only_for_streamed_final_sentences(
    aws_client, sdk_session, monkeypatch, elevenlabs, busy, stop_reason
):
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    clients = {
        name: sdk_session.create_client(
            name, region_name="ap-northeast-2", config=Config(signature_version=UNSIGNED)
        )
        for name in ("bedrock", "bedrock-runtime")
    }
    aws_client.side_effect = lambda service_name, **kw: clients[service_name]
    tool = {"toolUseId": "demo", "name": "get_schedule", "input": {"day": "화요일"}}
    first = response({"toolUse": tool}, "tool_use")
    first["output"]["message"]["content"].insert(0, {"text": "내부 조회 문구."})
    decisions = iter([first, response({"text": "READY"}, "end_turn")])
    requests = []

    def intercept(model, params, **kwargs):
        body = json.loads(params["body"])
        requests.append((model.name, body))
        # 도구 조회 후의 판단과 첫 스트림을 각각 거절한다. 재호출도 횟수에 포함한다.
        if busy == model.name and len(requests) > 1:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, model.name)
        if model.name == "Converse":
            reply = next(decisions)
        elif model.name == "ConverseStream":
            parts = ["화요일 오전 ", "10시입니다.", " 팀 회의예요!"]
            if stop_reason == "max_tokens":
                parts.append(" 미완성")
            reply = {
                "stream": iter(
                    [
                        {"messageStart": {"role": "assistant"}},
                        *[
                            {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": text}}}
                            for text in parts
                        ],
                        {"contentBlockStop": {"contentBlockIndex": 0}},
                        {"messageStop": {"stopReason": stop_reason}},
                        {
                            "metadata": {
                                "usage": {"inputTokens": 12, "outputTokens": 4, "totalTokens": 16}
                            }
                        },
                    ]
                )
            }
        else:
            pytest.fail(f"예상하지 않은 AWS 호출: {model.name}")
        return AWSResponse(params["url"], 200, {}, None), reply

    for client in clients.values():
        client.meta.events.register("before-call.*.*", intercept)

    with local_client() as client:
        response_data = client.post(
            "/runs",
            json={
                "mode": "bedrock",
                "message": "화요일 일정",
                "voice": True,
                "voice_character": "man",
            },
        )
        path = "/runs/" + response_data.json()["run_id"]
        raw = client.get(path + "/events").text
        assert client.get(path + "/events").text == raw
        result = client.get(path).json()
    usage = result["summary"]["bedrock"]
    assert usage["retries"] == 0
    assert usage["total_requests"] == len(requests)
    assert result["summary"]["tool_calls"] == 1
    assert len(result["lookups"]) == 1
    assert "내부 조회 문구" not in raw and "READY" not in raw
    if busy:
        expected = ["Converse", "Converse"]
        if busy == "ConverseStream":
            expected.append("ConverseStream")
        assert [name for name, _ in requests] == expected
        assert result["status"] == "failed"
        assert result["summary"]["failure_code"] == "BEDROCK_THROTTLED"
        assert usage.get("estimated_cost_usd") is None
        assert "event: audio\n" not in raw
        elevenlabs.assert_not_awaited()
        return
    notice = "\n\n(답변 길이 제한으로 여기까지 표시했어요.)" if stop_reason == "max_tokens" else ""
    assert result["message"] == "화요일 오전 10시입니다. 팀 회의예요!" + notice
    assert "미완성" not in raw and result["status"] == "completed"
    assert "task_failed" not in raw and raw.count("event: audio_end") == 2
    assert result["summary"]["model_calls"] == 3
    assert result["summary"]["input_tokens"] == 32
    assert result["summary"]["output_tokens"] == 14
    assert usage["agent_calls"] == 3 and usage["browser_calls"] == 0
    assert (usage["input_tokens"], usage["output_tokens"]) == (32, 14)
    assert "model_failed" not in raw
    assert [name for name, _ in requests] == [
        "Converse",
        "Converse",
        "ConverseStream",
    ]
    final = requests[2][1]
    assert [body["inferenceConfig"]["maxTokens"] for _, body in requests] == [1024, 1024, 4096]
    assert "toolConfig" not in final and final["projectIdentifier"] == "proj_test"
    assert "오전 10시 팀 회의" in final["messages"][-1]["content"][0]["text"]
    assert [json.loads(call.args[0].content) for call in elevenlabs.await_args_list] == [
        {"text": text, "model_id": "eleven_v4"}
        for text in ("화요일 오전 10시입니다.", "팀 회의예요!")
    ]
    assert all(
        call.args[0].url.path.endswith("/PDoCXqBQFGsvfO0hNkEs/stream")
        for call in elevenlabs.await_args_list
    )
    assert raw.count("event: audio\n") == raw.count(base64.b64encode(b"\x11\x22").decode()) == 2


def token_limits(converse):
    return [c.kwargs["inferenceConfig"]["maxTokens"] for c in converse.call_args_list]


def test_web_search_answer_has_room_for_source_links(aws_client, monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "exa")
    monkeypatch.setenv("EXA_API_KEY", "fixture-only")
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    search = AsyncMock(return_value=[])
    monkeypatch.setattr("app.integration.connectors.search.search", search)
    call = {"toolUseId": "search-1", "name": "web_search", "input": {"query": "용인 미용실"}}
    converse = aws_client.return_value.converse
    converse.side_effect = [
        response({"toolUse": call}, "tool_use"),
        response({"text": "검색 결과가 없습니다."}, "end_turn"),
    ]
    with local_client() as client:
        run = client.post(
            "/runs", json={"mode": "bedrock", "message": "용인 미용실 추천해줘"}
        ).json()
        client.get("/runs/" + run["run_id"] + "/events")
    search.assert_awaited_once_with("용인 미용실")
    assert token_limits(converse) == [1024, 3072]


def test_public_data_answer_has_room_to_combine_results(aws_client, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", "keyword")
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-only")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15095047,15148225")
    for name in ("HEARTS_MEMORY", "HEARTS_BROWSER", "EXA_API_KEY", "TAVILY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    fetch = Mock(return_value=[{"parking": 4, "waitTime": 12}])
    monkeypatch.setattr("app.integration.connectors.public_data._get", fetch)
    calls = [
        {"toolUse": {"toolUseId": name, "name": name, "input": {}}}
        for name in ("kr_icn_parking", "kr_icn_departure_crowds")
    ]
    routing = response(calls[0], "tool_use")
    routing["output"]["message"]["content"] = calls
    converse = aws_client.return_value.converse
    converse.side_effect = [routing, response({"text": "두 조회를 마쳤습니다."}, "end_turn")]
    with local_client() as client:
        run = client.post(
            "/runs", json={"mode": "bedrock", "message": "인천공항 주차 현황과 출국장 혼잡도"}
        ).json()
        path = "/runs/" + run["run_id"]
        client.get(path + "/events")
        assert client.get(path).json()["status"] == "completed"
    assert fetch.call_count == 2
    assert token_limits(converse) == [1024, 3072]
