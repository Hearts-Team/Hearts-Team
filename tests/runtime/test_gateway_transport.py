"""실제 SDK 아래의 HTTP 전송만 대체해 발신 직전 검사와 중복 전송 방지를 확인한다."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import pytest
from langchain_core.messages import HumanMessage
from openai import APIStatusError, APITimeoutError

from app.core import budget, gateway, key_usage, llm, throttling
from app.core.bedrock_limiter import shared_limiter
from app.core.config import OPENAI_MODEL_ID, ModelRole, ModelRoutes
from app.core.quota import QuotaManager
from app.core.usage import UsageTracker


@pytest.mark.parametrize("change", ["midnight", "stream-limit", "price"])
def test_openai_rechecks_budget_after_sdk_prepares_request(
    budget_path, monkeypatch, run_logs, change
):
    from app.core.pricing import PRICES

    stream = change == "stream-limit"
    now = datetime(2030, 4, 1, 23, 59, 59, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    monkeypatch.setattr(key_usage, "today", lambda: now.date())
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    private = "synthetic-openai-unsent"
    tracker = UsageTracker()
    prepared = []
    send = AsyncMock(side_effect=AssertionError("예산 변경 뒤 HTTP 전송"))
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)

    async def change_before_send(request):
        nonlocal now
        assert private.encode() in request.content
        prepared.append(json.loads(request.content).get("stream", False))
        with closing(sqlite3.connect(budget_path)) as db:
            ((day, amount),) = db.execute("SELECT day, amount FROM open_reservations")
            assert day == now.date().isoformat() and amount > 0
        if change == "price":
            monkeypatch.delitem(PRICES, ("openai", OPENAI_MODEL_ID))
        elif stream:
            monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "0")
        else:
            now += timedelta(seconds=1)

    async def scenario():
        model = llm.create_openai_model(api_key="offline-test")
        async with model.root_async_client as sdk:
            # SDK가 본문을 만든 뒤, Gateway의 마지막 전송 검사보다 먼저 바꾼다.
            sdk._client.event_hooks["request"].insert(0, change_before_send)
            options = dict(
                role=ModelRole.CHAT, model=model, context=tracker, messages=[HumanMessage(private)]
            )
            if stream:
                await gateway.stream(**options, on_chunk=lambda _: pytest.fail("미발신 응답"))
            else:
                await gateway.invoke(**options)

    with closing(key_usage.UsageLedger()) as meter:
        tracker.meter = meter, uuid4()
        with pytest.raises(budget.BudgetExceeded):
            asyncio.run(scenario())
        assert meter.report(2)[0].total.requests == 0
    assert prepared == [stream]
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


@pytest.mark.parametrize(
    "change", ["plan", "overrun", "expired", "memory", "late_plan", "late_overrun", "unversioned"]
)
def test_openai_rechecks_limits_and_evidence_before_send(budget_path, monkeypatch, change):
    from app.core.bedrock_limiter import EvidenceChanged, WaitBudget
    from app.core.quota import QuotaSubject
    from app.runtime.graph import CheckExpired

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    prepared = False
    checked = 0
    active = True
    limit = budget.NANO
    generation = 0

    class Plans:
        def current_generation(self, user):
            return None if change == "unversioned" else generation

        def daily_limit_nano(self, user):
            nonlocal active
            if prepared and change in ("expired", "memory"):
                active = False
            return limit

    def check_deadline():
        if not active and change == "expired":
            raise CheckExpired

    manager = QuotaManager(plans=Plans())
    subject = QuotaSubject.user(uuid4())
    tracker = UsageTracker(quotas=manager, quota_subject=subject)
    send = AsyncMock(return_value=httpx2.Response(429, json={"error": {}}))
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)

    async def request_ready(request):
        nonlocal prepared
        prepared = True

    async def scenario():
        other = await manager.reserve(subject, run_id=uuid4(), amount=1)

        async def verify():
            nonlocal checked, limit, generation
            if not active and change == "memory":
                raise EvidenceChanged
            if prepared:
                checked += 1
                if checked == (2 if change.startswith("late_") else 1):
                    if change.endswith("plan"):
                        limit = 0
                        generation += 1
                    elif change.endswith("overrun"):
                        await manager.settle(other, budget.NANO)

        model = llm.create_openai_model(api_key="offline-test")
        async with model.root_async_client as sdk:
            sdk._client.event_hooks["request"].insert(0, request_ready)
            await gateway.invoke(
                role=ModelRole.CHAT,
                model=model,
                context=tracker,
                messages=[HumanMessage("synthetic")],
                budget=WaitBudget(verify_send=verify, before_send=check_deadline),
            )

    expected = {"expired": CheckExpired, "memory": EvidenceChanged}.get(
        change, budget.BudgetExceeded
    )
    with pytest.raises(expected) as error:
        asyncio.run(scenario())
    if expected is budget.BudgetExceeded:
        assert (
            str(error.value)
            == {
                "plan": "user_daily",
                "overrun": "daily",
                "late_overrun": "daily",
                "late_plan": "policy_unavailable",
                "unversioned": "policy_unavailable",
            }[change]
        )
    assert checked and tracker.summary() is None
    send.assert_not_called()
    with closing(sqlite3.connect(budget_path)) as db:
        assert db.execute("SELECT amount FROM open_reservations").fetchall() == (
            [] if change.endswith("overrun") else [(1,)]
        )
        assert dict(db.execute("SELECT bucket, amount FROM spend"))[f"run:{tracker.run_id}"] == 0


def test_openai_cancel_before_send_blocks_late_http(budget_path, monkeypatch, run_logs):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    tracker = UsageTracker()
    send = AsyncMock(side_effect=AssertionError("취소 반환 뒤 HTTP 전송"))
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)

    async def scenario():
        ready, resume, resumed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        worker = None

        async def pause(request):
            nonlocal worker
            worker = asyncio.current_task()
            ready.set()
            try:
                await resume.wait()
            except asyncio.CancelledError:
                # 하위 SDK 작업이 취소를 삼키고 나머지 HTTP 훅으로 진행하는 경우다.
                await resume.wait()
            resumed.set()

        model = llm.create_openai_model(api_key="offline-test")
        async with model.root_async_client as sdk:
            sdk._client.event_hooks["request"].insert(0, pause)
            call = asyncio.create_task(
                gateway.invoke(
                    role=ModelRole.CHAT,
                    model=model,
                    context=tracker,
                    messages=[HumanMessage("synthetic-cancel")],
                )
            )
            try:
                await asyncio.wait_for(ready.wait(), 3)
                call.cancel()
                await asyncio.wait({call}, timeout=3)
                assert call.cancelled() and worker is not None and not worker.done()
            finally:
                resume.set()
            await asyncio.wait({worker}, timeout=3)
            assert resumed.is_set() and worker.done()

    with closing(key_usage.UsageLedger()) as meter:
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


@pytest.mark.parametrize("fault", ["timeout", "503", "429", "429-off"])
def test_unknown_acceptance_does_not_allocate_a_second_attempt(tmp_path, monkeypatch, fault):
    path = tmp_path / "ledger.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    requests, holds = [], []
    start = datetime(2030, 4, 1, 23, 59, 59, tzinfo=budget.KST)
    now = start
    monkeypatch.setattr(budget, "_now", lambda: now)

    class ObservedQuota(QuotaManager):
        async def reserve(self, *args, **kwargs):
            hold = await super().reserve(*args, **kwargs)
            holds.append(hold.amount)
            return hold

    async def send(transport, request):
        nonlocal now
        requests.append(request.method)
        now += timedelta(seconds=1)
        if fault == "timeout":
            raise httpx2.ReadTimeout("offline", request=request)
        return httpx2.Response(
            429 if fault.startswith("429") else 503,
            headers={"retry-after-ms": "1"},
            json={"error": {}},
        )

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    tracker = UsageTracker(routes=ModelRoutes.load("openai"), quotas=ObservedQuota())

    async def scenario():
        limiter = shared_limiter()
        acquire = AsyncMock(wraps=limiter._acquire)
        monkeypatch.setattr(limiter, "_acquire", acquire)
        model = llm.create_openai_model(model_id=OPENAI_MODEL_ID)
        try:
            with pytest.raises(APITimeoutError if fault == "timeout" else APIStatusError) as error:
                await gateway.invoke(
                    role=ModelRole.CHAT,
                    context=tracker,
                    model=model,
                    messages=[HumanMessage("가상 요청")],
                    **({"delays": ()} if fault == "429-off" else {}),
                )
            expected = "OPENAI_THROTTLED" if fault.startswith("429") else "MODEL_UNAVAILABLE"
            assert throttling.failure_code(error.value) == expected
        finally:
            await model.root_async_client.close()
        return acquire.await_count

    tickets = asyncio.run(scenario())
    assert (tickets, len(holds), len(requests)) == (1, 1, 1)
    assert requests == ["POST"]
    summary = tracker.summary()
    assert summary.total_requests == 1 and summary.retries == 0
    assert summary.estimated_cost_usd is summary.input_tokens is summary.output_tokens is None
    with sqlite3.connect(path) as db:
        balances = dict(db.execute("SELECT bucket, amount FROM spend"))
        assert db.execute("SELECT amount FROM daily_holds").fetchall() == [(holds[0],)]
        assert db.execute("SELECT day, pending FROM open_reservations").fetchall() == [
            (start.date().isoformat(), 1)
        ]
        assert balances[f"daily:{start.date()}"] == holds[0]
        assert f"daily:{now.date()}" not in balances
    assert balances["run:" + str(tracker.run_id)] == holds[0] > 0


@pytest.mark.parametrize("explicit", [False, True])
def test_sdk_does_not_forward_an_ambiguous_post(monkeypatch, explicit):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("OPENAI_PROXY", "http://example.invalid:8800")
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid:8800")
    requests = []

    async def redirect(transport, request):
        requests.append(request.url.path)
        return httpx2.Response(307, headers={"location": "/v1/replayed"}, json={})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", redirect)

    async def scenario():
        model = llm.create_openai_model(
            model_id=OPENAI_MODEL_ID, api_key="offline-test" if explicit else None
        )
        async with model.root_async_client as sdk:
            assert sdk.max_retries == 0
            assert not sdk._client.trust_env and not sdk._client.follow_redirects
            with pytest.raises(APIStatusError) as error:
                await sdk.responses.create(model=OPENAI_MODEL_ID, input="가상 요청")
            assert error.value.status_code == 307

    asyncio.run(scenario())
    assert requests == ["/v1/responses"]
