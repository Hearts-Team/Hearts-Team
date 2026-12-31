"""Model admission and scheduling in the real event loop, with no external requests."""

import asyncio
from uuid import UUID

import httpx2
import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.core import gateway, llm
from app.core.bedrock_limiter import (
    BedrockLimiter,
    BedrockQueueTimeout,
    RequestTiming,
    WaitBudget,
    shared_limiter,
    wait_scope,
)
from app.core.budget import BudgetExceeded
from app.core.config import ModelRole
from app.core.model_queue import Allocation, Lane, Policy, Work
from app.core.quota import QuotaManager, QuotaSubject
from app.core.usage import UsageTracker, _Step, _work
from tests.runtime.openai_helpers import message, response


def person(n):
    return QuotaSubject.user(UUID(int=n))


def test_classification_uses_server_origin_first_position_and_actual_input():
    messages = [SystemMessage("system"), HumanMessage("짧은 질문")]
    tracker = UsageTracker(quota_subject=person(7))
    tracker.short_candidate = tracker.direct_request = True
    step = _Step(ModelRole.CHAT)
    assert _work(tracker, step, messages, 1024, {}).lane is Lane.DIRECT
    with tracker.log.call("model", 1):
        assert _work(tracker, step, messages, 1024, {}).lane is Lane.SHORT
        assert _work(tracker, step, messages, 1024, {}).lane is Lane.DIRECT
    assert _work(tracker, _Step(ModelRole.MEMORY_SELECT), [], None, {}).lane is Lane.DIRECT
    tracker.direct_request = False
    assert _work(tracker, step, messages, 1024, {}).lane is Lane.BACKGROUND
    tracker.direct_request = True
    tracker.background = True
    assert _work(tracker, step, messages, 1024, {}).lane is Lane.BACKGROUND
    assert _work(UsageTracker(), _Step(ModelRole.MAIL_GROUP), [], None, {}).lane is Lane.BACKGROUND
    for role, body, limit, options, saved in [
        (ModelRole.AGENT, messages, 1024, {}, None),
        (ModelRole.BROWSER_PLAN, messages, 1024, {}, None),
        (ModelRole.CHAT, messages, 1024, {"tools": ["file"]}, None),
        (ModelRole.CHAT, messages, 1024, {}, tracker.snapshot()),
        (ModelRole.CHAT, messages, 1025, {}, None),
        (ModelRole.CHAT, [messages[0], HumanMessage("x" * 257)], 1024, {}, None),
        (
            ModelRole.CHAT,
            [messages[0], HumanMessage([{"type": "text", "text": "file"}])],
            1024,
            {},
            None,
        ),
    ]:
        other = UsageTracker(saved, quota_subject=person(1))
        other.direct_request = other.short_candidate = True
        with other.log.call("model", 1):
            assert _work(other, _Step(role), body, limit, options).lane is Lane.DIRECT


def test_gateway_sends_once_with_verified_owner_and_keeps_priority_off_wire(
    monkeypatch, budget_path
):
    monkeypatch.setenv("HEARTS_LLM_ALLOCATION", "reserved")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    sent = []
    owner = person(1)
    manager = QuotaManager(person_of=lambda _: owner.id)

    async def send(transport, request):
        limiter = shared_limiter()
        sent.append((limiter.queue.protected, dict(limiter.queue.running)))
        assert b"short_candidate" not in request.content and b"queue_owner" not in request.content
        return httpx2.Response(**response(message("done")))

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)

    async def scenario():
        model = llm.create_openai_model(api_key="offline-test")
        try:
            for i in (2, 3):
                tracker = UsageTracker(quotas=manager, quota_subject=QuotaSubject.key(UUID(int=i)))
                tracker.short_candidate = tracker.direct_request = True
                with tracker.log.call("model", 1):
                    await gateway.invoke(
                        role=ModelRole.CHAT,
                        model=model,
                        context=tracker,
                        messages=[SystemMessage("system"), HumanMessage("test")],
                    )
                assert tracker.summary().total_requests == 1
            assert sent == [(True, {owner: 1})] * 2
            assert not shared_limiter().queue.running
        finally:
            await model.root_async_client.close()

    asyncio.run(scenario())


def test_direct_and_background_rotate_and_pending_owners_take_turns():
    async def scenario():
        limiter = BedrockLimiter(capacity=1, policy=Policy(Allocation.RESERVED))
        order = []

        async def submit(i):
            lane = Lane.BACKGROUND if i == 3 else Lane.DIRECT
            async with limiter.request("m", work=Work(lane, person(i))):
                order.append(i)
                assert not limiter.queue.protected

        async with limiter.request("hold"):
            tasks = [asyncio.create_task(submit(i)) for i in (1, 1, 1, 2, 2, 2, 3, 3, 3)]
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order == [1, 2, 3, 1, 2, 3, 1, 2, 3]
        assert not any(limiter.queue.turns.values())
        assert not limiter.queue.outstanding.total()

    asyncio.run(scenario())


def test_reserved_slot_cannot_be_used_by_retry_or_background_and_does_not_preempt():
    async def scenario():
        limiter = BedrockLimiter(capacity=2, policy=Policy(Allocation.RESERVED))
        seen = []

        async def submit(lane, retry=False):
            with wait_scope(WaitBudget(sent=int(retry))):
                async with limiter.request("m", work=Work(lane, person(2))):
                    seen.append((lane, limiter.queue.protected))

        async with limiter.request("hold"):
            retry = asyncio.create_task(submit(Lane.SHORT, True))
            background = asyncio.create_task(submit(Lane.BACKGROUND))
            await asyncio.sleep(0)
            assert not seen
            await submit(Lane.SHORT)
            assert seen == [(Lane.SHORT, True)] and limiter._active == 1
        await asyncio.gather(retry, background)
        assert seen[1:] == [(Lane.SHORT, False), (Lane.BACKGROUND, False)]

    asyncio.run(scenario())


def test_adaptive_lends_unused_capacity_and_wakes_without_another_release():
    async def scenario():
        limiter = BedrockLimiter(capacity=2, policy=Policy(Allocation.ADAPTIVE, hold_seconds=0.02))
        async with limiter.request("hold"):
            async with limiter.request("other"):
                assert limiter._active == 2
            async with limiter.request("m", work=Work(Lane.SHORT, person(3))):
                assert limiter.queue.protected
            async with asyncio.timeout(1), limiter.request("b", work=Work(Lane.BACKGROUND)):
                assert asyncio.get_running_loop().time() >= limiter.queue.warm_until
                assert limiter._active == 2 and not limiter.queue.protected

    asyncio.run(scenario())


def test_per_owner_and_class_limits_release_after_cancel_lookup_and_guard_failure():
    async def scenario():
        limiter = BedrockLimiter(
            capacity=2,
            policy=Policy(max_per_owner=1, outstanding_per_owner=2, outstanding_per_lane=3),
        )
        direct = Work(Lane.DIRECT, person(1))

        async def submit(work=direct):
            async with limiter.request("m", work=work):
                return True

        async with limiter.request("hold", work=direct):
            waiting = asyncio.create_task(submit())
            await asyncio.sleep(0)
            assert not waiting.done()
            with pytest.raises(BedrockQueueTimeout):
                await submit()
            assert await submit(Work(Lane.BACKGROUND, person(2)))
            with pytest.raises(BedrockQueueTimeout):
                await submit(Work(Lane.BACKGROUND, person(1)))
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        unavailable = QuotaManager(person_of=lambda _: None)
        key = QuotaSubject.key(UUID(int=1))
        with pytest.raises(BudgetExceeded):
            async with limiter.request(
                "m", work=Work(Lane.DIRECT, key), identify=lambda: unavailable.queue_owner(key)
            ):
                pytest.fail("unresolved owner")

        def stop():
            raise RuntimeError("stale")

        with wait_scope(WaitBudget(before_send=stop)), pytest.raises(RuntimeError, match="stale"):
            await submit()
        assert not limiter._pending and limiter._active == 0
        assert not limiter.queue.by_owner and not limiter.queue.outstanding.total()
        assert not any(limiter.queue.turns.values())

    asyncio.run(scenario())


def test_cancelled_protected_attempt_holds_capacity_until_sdk_finishes():
    async def scenario():
        limiter = BedrockLimiter(capacity=2, policy=Policy(Allocation.RESERVED))
        entered = asyncio.Event()
        release = asyncio.Event()

        async def sdk():
            entered.set()
            await release.wait()

        async def first():
            async with limiter.request("m", work=Work(Lane.SHORT, person(1))) as wait:
                await wait(sdk())

        async def next_task():
            async with limiter.request("m", work=Work(Lane.SHORT, person(2))):
                assert limiter.queue.running == {person(2): 1}

        async with limiter.request("hold"):
            task = asyncio.create_task(first())
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            queued = asyncio.create_task(next_task())
            await asyncio.sleep(0)
            assert limiter._active == 2 and limiter.queue.protected and not queued.done()
            release.set()
            await asyncio.wait_for(queued, 1)
            assert limiter._active == 1 and not limiter.queue.protected
        assert not limiter.queue.by_owner and not limiter._pending

    asyncio.run(scenario())


def test_pending_quota_lookup_is_bounded_and_never_consumes_a_model_slot():
    async def scenario():
        limiter = BedrockLimiter(capacity=1, policy=Policy(outstanding_per_lane=1))
        work = Work(Lane.DIRECT, person(1))
        started = asyncio.Event()

        async def identify():
            started.set()
            await asyncio.Event().wait()

        async def submit():
            async with limiter.request("m", work=work, identify=identify):
                pytest.fail("lookup still pending")

        task = asyncio.create_task(submit())
        await started.wait()
        with pytest.raises(BedrockQueueTimeout):
            await submit()
        async with limiter.request("m", work=Work(Lane.BACKGROUND, person(2))):
            assert limiter._active == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert limiter.queue.outstanding.total() == 0 and not limiter._pending

    asyncio.run(scenario())


def test_another_users_retry_does_not_restart_the_first_send_burst():
    async def scenario():
        limiter = BedrockLimiter(capacity=1)
        order = []

        async def send(owner, retry):
            with wait_scope(WaitBudget(sent=int(retry))):
                async with limiter.request("m", work=Work(Lane.DIRECT, person(owner))):
                    order.append((owner, retry))

        async with limiter.request("hold"):
            tasks = [asyncio.create_task(send(1, True))]
            tasks += [asyncio.create_task(send(1, False)) for _ in range(6)]
            tasks += [asyncio.create_task(send(2, True)) for _ in range(6)]
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order[:8] == [(1, False), (2, True)] * 4
        assert order[8] == (1, True)

    asyncio.run(scenario())


def test_real_run_keeps_default_tools_and_only_short_chat_gets_priority(monkeypatch, budget_path):
    import json

    from app.core.config import LUNA_MODEL_ID
    from app.runtime import checkpoint, runs
    from tests.runtime.run_helpers import new_scope

    monkeypatch.setenv("HEARTS_LLM_ALLOCATION", "reserved")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    for key in (
        "HEARTS_MEMORY",
        "HEARTS_BROWSER",
        "TAVILY_API_KEY",
        "EXA_API_KEY",
        "PUBLIC_DATA_SERVICE_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    sent = []

    async def send(transport, request):
        body = json.loads(request.content)
        sent.append((shared_limiter().queue.protected, sorted(t["name"] for t in body["tools"])))
        return httpx2.Response(**response(message("done"), model=LUNA_MODEL_ID))

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)

    async def scenario():
        storage = checkpoint.memory_storage()
        for prompt, browser in (
            ("안녕하세요, 오늘은 어때요?", False),
            ("도서관 전화번호를 검색해 줘", False),
            ("안녕하세요, 오늘은 어때요?", True),
        ):
            if browser:
                monkeypatch.setenv("HEARTS_BROWSER", "1")
            run = runs.Run(prompt, "openai", new_scope(), storage=storage, usage_key_id=UUID(int=3))
            await run.worker
            assert run.view().message == "done"
        assert sent == [
            (True, ["ask_user", "get_schedule", "plan_task"]),
            (False, ["ask_user", "get_schedule", "plan_task"]),
            (False, ["ask_user", "browser_use", "get_schedule", "plan_task"]),
        ]

    asyncio.run(scenario())


def test_expiring_first_retry_does_not_restart_pending_retries():
    async def scenario():
        limiter = BedrockLimiter(capacity=1)
        fourth = asyncio.Event()
        go = asyncio.Event()
        order = []

        async def send(name):
            with wait_scope(WaitBudget(sent=int(isinstance(name, str)))):
                async with limiter.request("m", work=Work(Lane.DIRECT, person(1))):
                    order.append(name)
                    if name == 4:
                        fourth.set()
                        await go.wait()

        async with limiter.request("hold"):
            tasks = [asyncio.create_task(send(i)) for i in ("a", "b", 1, 2, 3, 4, 5)]
            await asyncio.sleep(0)
        await asyncio.wait_for(fourth.wait(), 1)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        go.set()
        await asyncio.gather(*tasks[1:])
        assert order == [1, 2, 3, 4, "b", 5]

    asyncio.run(scenario())


def test_shared_prioritizes_direct_over_background_without_skipping_older_direct():
    async def scenario():
        order = []
        limiter = BedrockLimiter(policy=Policy(Allocation.SHARED), capacity=2)

        async def send(lane):
            async with limiter.request("chat", work=Work(lane, person(1))):
                order.append(lane)

        async with limiter.request("hold"), limiter.request("hold"):
            tasks = [
                asyncio.create_task(send(lane))
                for lane in (Lane.BACKGROUND, Lane.DIRECT, Lane.SHORT, Lane.DIRECT)
            ]
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order == [Lane.DIRECT, Lane.SHORT, Lane.BACKGROUND, Lane.DIRECT]

    asyncio.run(scenario())


def test_lookup_deadline_is_part_of_queue_time_even_before_owner_resolution():
    async def scenario():
        limiter = BedrockLimiter()
        budget = WaitBudget(limit=0.015)
        timing = RequestTiming()

        async def lookup():
            await asyncio.Event().wait()

        with wait_scope(budget), pytest.raises(BedrockQueueTimeout):
            async with limiter.request(
                "chat", work=Work(Lane.SHORT, person(1)), identify=lookup, timing=timing
            ):
                pytest.fail("lookup exceeded budget")
        assert timing.observed and 0 < timing.queue_wait <= budget.waited
        assert budget.sent == 0 and not limiter.queue.outstanding.total()
        assert not limiter._pending and limiter._active == 0

    asyncio.run(scenario())
