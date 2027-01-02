"""실제 Gateway와 OpenAI SDK를 지나 HTTP만 합성 응답으로 바꾼다."""

import asyncio
import json
from contextlib import closing
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from openai import APIStatusError
from pydantic import BaseModel, ConfigDict

from app.contracts import Task
from app.core import budget, gateway, key_usage, llm, usage
from app.core.bedrock_limiter import WaitBudget, shared_limiter
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole
from app.core.model_queue import Lane
from app.core.plan_transport import PlanBinding, PlanBlocked
from app.core.pricing import PRICES
from app.core.quota import QuotaSubject
from app.core.usage import UsageTracker, using
from app.runtime import AgentRuntime
from app.runtime.trace import RunTrace

from .openai_helpers import call, response
from .run_helpers import new_scope
from .test_gateway_plan_limits import ledger as ledger
from .test_gateway_plan_limits import move, plan, query
from .test_gateway_plan_routing import request

INPUT = 8192
OUTPUT = 512
HOLD = INPUT + OUTPUT


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str
    choices: list[str]
    remainder: Literal["none"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: Literal["none", "dependent_constraints"]
    targets: list[str]


class ReadPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    parts: list[Part]
    review: Review


def example(ledger, purpose="initial_read"):
    data = plan(purpose, cost_nano=HOLD if purpose == "initial_read" else HOLD * 2, tokens=HOLD)
    data = data.model_copy(update={"input_tokens": INPUT, "output_tokens": OUTPUT})
    e = data.evidence
    tracker = UsageTracker(
        run_id=e.execution.run_id, quotas=ledger.manager, quota_subject=ledger.subject
    )
    payload = {"request": "출발과 도착", "constraints": [], "options": ["출발", "도착"]}
    args = {
        "parts": [{"text": payload["request"], "choices": payload["options"], "remainder": "none"}]
    }
    if purpose == "initial_read":
        args["review"] = {"code": "dependent_constraints", "targets": payload["options"]}
        schema = ReadPlan
    else:
        from pydantic import create_model

        schema = create_model(
            "ReadPlan", parts=(list[Part], ...), __config__=ConfigDict(strict=True, extra="forbid")
        )
    case = SimpleNamespace(
        data=data,
        accepted=[],
        tracker=tracker,
        args=args,
        role=e.registration.role,
        messages=[
            SystemMessage("공개 단계만 선택"),
            HumanMessage(json.dumps(payload, ensure_ascii=False)),
        ],
    )

    def accept(origin, attempt, reply):
        case.accepted.append((origin, attempt, reply.tool_calls[0]["id"]))
        return True

    case.binding = PlanBinding(
        request(e),
        e.registration,
        schema,
        lambda: case.data,
        lambda snapshot, texts, body: json.loads(texts[1]) == payload,
        accept,
    )
    return case


async def invoke(case):
    return await gateway.invoke(
        role=case.role,
        messages=case.messages,
        context=case.tracker,
        tools=case.binding,
        model=object(),
        delays=[0, 0],
    )


@pytest.fixture
def wire(monkeypatch, ledger):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    state = SimpleNamespace(sent=[], reply=None, hook=None)

    async def send(req):
        payload = json.loads(req.content)
        state.sent.append(payload)
        assert query(
            ledger,
            "SELECT c.attempt, r.amount FROM plan_calls c "
            "JOIN open_reservations r USING(attempt) JOIN reservation_starts s USING(attempt) "
            "WHERE c.state='dispatch'",
        ) == [
            (
                state.attempt.hex
                if hasattr(state, "attempt")
                else query(ledger, "SELECT attempt FROM plan_calls")[0][0],
                HOLD if payload["model"] == LUNA_MODEL_ID else HOLD * 2,
            )
        ]
        assert query(ledger, "SELECT count(*) FROM open_reservations") == [(1,)]
        if state.hook:
            await state.hook()
        return httpx.Response(request=req, **state.reply)

    monkeypatch.setattr(
        llm,
        "DefaultAsyncHttpxClient",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(send)),
    )
    return state


def test_prepared_reservation_reaches_sdk_once(ledger, wire):
    case = example(ledger)
    assert move(ledger, case.data).action == "queued"
    prepared = move(ledger, case.data, "prepare")
    wire.attempt = prepared.attempt_id
    case.binding = replace(case.binding, prepared=prepared.reservation)
    wire.reply = response(call("ReadPlan", **case.args), model=LUNA_MODEL_ID)
    # 기존 Agent Loop가 실제로 사용하는 호출 문맥에서 같은 예약과 사용량이 이어져야 한다.
    task = Task(
        task_id=case.tracker.task_id,
        scope=new_scope(),
        source="user",
        goal="출발과 도착",
        constraints=[],
    )
    trace = RunTrace(task, None, run_id=case.tracker.run_id)
    trace.usage = case.tracker
    runtime = AgentRuntime(model=object())
    with using(trace.usage):
        reply = asyncio.run(
            trace.invoke_model(
                runtime._reply(
                    trace,
                    case.messages,
                    state={"messages": case.messages},
                    role=case.role,
                    bindings=case.binding,
                )
            )
        )
    assert (trace.model_calls, trace.measured_calls, trace.input_tokens, trace.output_tokens) == (
        1,
        1,
        12,
        4,
    )
    assert reply.tool_calls[0]["args"] == case.args
    assert case.accepted == [(case.data.evidence.call, wire.attempt, "call_1")]
    assert len(wire.sent) == 1 and wire.sent[0]["model"] == LUNA_MODEL_ID
    assert query(ledger, "SELECT amount FROM spend WHERE bucket LIKE 'run:%'") == [(16,)]
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert case.tracker.agent_calls == 1 and case.tracker.retries == 0
    assert case.tracker.summary().total_requests == 1


def test_fresh_terra_has_one_attempt_and_no_proposal(ledger, wire):
    case = example(ledger, "dependent_plan")
    wire.reply = response(call("ReadPlan", **case.args), model=OPENAI_MODEL_ID)
    reply = asyncio.run(invoke(case))
    assert reply.tool_calls[0]["args"] == case.args
    assert len(case.accepted) == len(wire.sent) == 1
    assert wire.sent[0]["model"] == OPENAI_MODEL_ID
    assert query(ledger, "SELECT deep,state FROM plan_calls") == [(1, "dispatch")]
    assert query(ledger, "SELECT amount FROM spend WHERE bucket LIKE 'run:%'") == [(32,)]
    with pytest.raises(PlanBlocked, match="inspect_original"):
        asyncio.run(invoke(case))
    assert len(wire.sent) == 1


def test_plan_uses_verified_queue_owner_and_original_usage_key(ledger, wire, monkeypatch):
    person = uuid4()
    manager = replace(ledger.manager, person_of=lambda _: person)
    case = example(replace(ledger, manager=manager))
    case.data = case.data.model_copy(update={"key_owner": person})
    case.tracker.direct_request = case.tracker.short_candidate = True
    monkeypatch.setattr(key_usage, "today", lambda: budget._now().date())

    async def check_queue():
        queue = shared_limiter().queue
        assert queue.running == {QuotaSubject.user(person): 1}
        assert queue.outstanding[Lane.DIRECT] == 1
        assert not queue.outstanding[Lane.SHORT]

    wire.hook = check_queue
    wire.reply = response(call("ReadPlan", **case.args), model=LUNA_MODEL_ID)
    with closing(key_usage.UsageLedger()) as meter:
        case.tracker.meter = meter, ledger.subject.id
        asyncio.run(invoke(case))
        report, _ = meter.report(1, ledger.subject.id)
        assert report.total.requests == 1 and report.total.total_tokens == 16
        assert report.total.estimated_cost_usd == 16 / budget.NANO
        assert not meter.report(1, person)[0].total.requests


@pytest.mark.parametrize("stage", ["admit", "dispatch"])
def test_plan_preserves_daily_budget_alerts(ledger, wire, monkeypatch, stage):
    case = example(ledger)
    monkeypatch.setattr(usage, "today", lambda: budget._now().date())
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")

    def lower_limit(snapshot, texts, body):
        if stage == "admit" or body is not None:
            monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0")
        return True

    case.binding = replace(case.binding, allow_input=lower_limit)
    with pytest.raises(budget.BudgetExceeded, match="cost"):
        asyncio.run(invoke(case))
    assert not wire.sent and case.tracker.summary() is None
    assert [(a.scope, a.status) for a in case.tracker.budget_alerts] == [("key", "exhausted")]
    expected = "inspect_original" if stage == "admit" else "closed"
    assert move(ledger, case.data, "inspect").reason == expected
    assert not query(ledger, "SELECT * FROM open_reservations")


def test_removed_server_run_limit_stops_sdk_and_refunds(ledger, wire, monkeypatch):
    case = example(ledger)

    def remove_limit(snapshot, texts, body):
        if body is not None:
            monkeypatch.delenv("HEARTS_LLM_RUN_USD", raising=False)
        return True

    case.binding = replace(case.binding, allow_input=remove_limit)
    with pytest.raises(PlanBlocked, match="policy_unavailable"):
        asyncio.run(invoke(case))
    assert not wire.sent and not case.accepted
    assert case.tracker.summary() is None
    assert query(ledger, "SELECT state FROM plan_calls") == [("closed",)]
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert not query(ledger, "SELECT * FROM spend WHERE amount<>0")


def test_owner_change_before_dispatch_refunds_only_original_hold(ledger, wire):
    person = uuid4()
    manager = replace(ledger.manager, person_of=lambda _: person)
    case = example(replace(ledger, manager=manager))
    case.data = case.data.model_copy(update={"key_owner": person})

    def change_owner(snapshot, texts, body):
        nonlocal person
        if body is not None:
            person = uuid4()
        return True

    case.binding = replace(case.binding, allow_input=change_owner)
    with pytest.raises(PlanBlocked, match="owner_changed"):
        asyncio.run(invoke(case))
    assert not wire.sent and case.tracker.summary() is None
    assert query(ledger, "SELECT state FROM plan_calls") == [("closed",)]
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert not query(ledger, "SELECT * FROM spend WHERE amount<>0")


@pytest.mark.parametrize("change", ["input", "tool", "metadata"])
def test_plan_checks_final_sdk_body_against_registered_inputs(ledger, wire, monkeypatch, change):
    case = example(ledger)
    original = llm._LimitedOpenAI._get_request_payload

    def changed(self, *args, **kwargs):
        payload = original(self, *args, **kwargs)
        if change == "input":
            payload["input"][1]["content"] += "다른 요청"
        elif change == "tool":
            payload["tools"][0]["description"] = "다른 도구"
        else:
            payload["metadata"] = {"unregistered": "다른 값"}
        return payload

    monkeypatch.setattr(llm._LimitedOpenAI, "_get_request_payload", changed)
    with pytest.raises(PlanBlocked, match="invalid_plan_input"):
        asyncio.run(invoke(case))
    assert not wire.sent and not case.accepted and case.tracker.summary() is None
    assert not query(ledger, "SELECT * FROM open_reservations")


@pytest.mark.parametrize(
    "wrong", ["role", "run", "schema", "unknown", "denied", "id", "alternative"]
)
def test_no_unregistered_plan_fallback(ledger, wire, wrong):
    case = example(ledger)
    if wrong == "role":
        case.role = ModelRole.REASON
    elif wrong == "run":
        case.tracker.run_id = uuid4()
    elif wrong == "schema":
        case.binding = replace(case.binding, schema=example(ledger, "required_plan").binding.schema)
    elif wrong == "unknown":
        case.binding = replace(case.binding, read=lambda: None)
    elif wrong == "denied":
        case.binding = replace(case.binding, allow_input=lambda *_: False)
    elif wrong == "id":
        case.binding = replace(case.binding, request={**case.binding.request, "review": True})
    else:
        case.data = case.data.model_copy(
            update={"evidence": case.data.evidence.model_copy(update={"slot": "alternative"})}
        )
    with pytest.raises(PlanBlocked):
        asyncio.run(invoke(case))
    assert not wire.sent and not case.accepted and case.tracker.summary() is None


@pytest.mark.parametrize("change", ["reassigned", "lowered", "input", "estimate"])
def test_final_check_closes_unsent_attempt(ledger, wire, change):
    case = example(ledger)

    def validate(snapshot, texts, body):
        if body is not None:
            if change == "reassigned":
                e = snapshot.evidence
                changed = e.execution.model_copy(update={"generation": e.execution.generation + 1})
                case.data = snapshot.model_copy(
                    update={"evidence": e.model_copy(update={"current_execution": changed})}
                )
            if change == "lowered":
                case.data = snapshot.model_copy(
                    update={"limits": snapshot.limits.model_copy(update={"cost_nano": HOLD - 1})}
                )
            if change == "input":
                return False
        return True

    if change == "estimate":
        case.data = case.data.model_copy(update={"input_tokens": 1})
    case.binding = replace(case.binding, allow_input=validate)
    error = budget.BudgetExceeded if change in ("lowered", "estimate") else PlanBlocked
    with pytest.raises(error):
        asyncio.run(invoke(case))
    assert not case.accepted and not wire.sent
    assert case.tracker.summary() is None
    assert query(ledger, "SELECT state FROM plan_calls") == [("closed",)]
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert not query(ledger, "SELECT * FROM spend WHERE amount<>0")


def test_concurrent_handoff_loser_cannot_refund_winner(ledger, wire):
    case = example(ledger)
    assert move(ledger, case.data).action == "queued"
    ready = move(ledger, case.data, "prepare")
    wire.attempt = ready.attempt_id
    wire.reply = response(call("ReadPlan", **case.args), model=LUNA_MODEL_ID)
    case.binding = replace(case.binding, prepared=ready.reservation)

    async def compete():
        arrived = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            arrived.set()
            await release.wait()

        wire.hook = hold
        tasks = [asyncio.create_task(invoke(case)) for _ in range(2)]
        try:
            await asyncio.wait_for(arrived.wait(), 5)
            await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            assert sum(task.done() for task in tasks) == 1
            assert query(ledger, "SELECT attempt,amount FROM open_reservations") == [
                (wire.attempt.hex, HOLD)
            ]
        finally:
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        assert sum(isinstance(r, PlanBlocked) for r in results) == 1

    asyncio.run(compete())
    assert len(wire.sent) == len(case.accepted) == 1
    assert not query(ledger, "SELECT * FROM open_reservations")


def test_429_stays_pending_without_retry(ledger, wire):
    case = example(ledger)
    wire.reply = {"status_code": 429, "json": {"error": {"message": "busy"}}}
    with pytest.raises(APIStatusError):
        asyncio.run(invoke(case))
    assert len(wire.sent) == 1 and case.tracker.retries == 0 and not case.accepted
    assert query(ledger, "SELECT amount,pending FROM open_reservations") == [(HOLD, 1)]
    assert not ledger.withdraw(case.data.evidence.call)


@pytest.mark.parametrize("invalid", ["duplicate", "partial", "review", "late", "l4"])
def test_invalid_or_late_reply_is_charged_but_not_adopted(ledger, wire, invalid):
    case = example(ledger)
    item = call("ReadPlan", **case.args)
    if invalid == "duplicate":
        item["arguments"] = item["arguments"].replace('"parts":', '"parts":[],"parts":')
    if invalid == "review":
        item["arguments"] = json.dumps({"parts": case.args["parts"]})
    if invalid == "late":

        async def revoke():
            e = case.data.evidence.model_copy(update={"authorized": False})
            case.data = case.data.model_copy(update={"evidence": e})

        wire.hook = revoke
    if invalid == "l4":
        case.binding = replace(case.binding, accept=lambda *_: False)
    wire.reply = response(
        item, model=LUNA_MODEL_ID, status="incomplete" if invalid == "partial" else "completed"
    )
    with pytest.raises(PlanBlocked):
        asyncio.run(invoke(case))
    assert len(wire.sent) == 1 and not case.accepted
    assert query(ledger, "SELECT amount FROM spend WHERE bucket LIKE 'run:%'") == [(16,)]
    assert not query(ledger, "SELECT * FROM open_reservations")


@pytest.mark.parametrize("sent", [False, True])
def test_cancellation_either_refunds_or_keeps_pending(ledger, wire, sent):
    case = example(ledger)

    async def run():
        ready = asyncio.Event()
        pending = asyncio.Event()
        checked = False

        async def pause():
            ready.set()
            await pending.wait()

        def allow(snapshot, texts, body):
            nonlocal checked
            checked = body is not None
            return True

        async def verify():
            if checked and not sent:
                await pause()

        case.binding = replace(case.binding, allow_input=allow)
        if sent:
            wire.hook = pause
        task = asyncio.create_task(
            gateway.invoke(
                role=case.role,
                context=case.tracker,
                tools=case.binding,
                messages=case.messages,
                budget=WaitBudget(verify_input=verify),
            )
        )
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        pending.set()

    asyncio.run(run())
    assert len(wire.sent) == int(sent) and not case.accepted
    assert query(ledger, "SELECT amount,pending FROM open_reservations") == (
        [(HOLD, 1)] if sent else []
    )
    assert case.tracker.agent_calls == int(sent)


def test_wrong_billing_model_keeps_original_hold(ledger, wire):
    case = example(ledger)
    wire.reply = response(call("ReadPlan", **case.args), model=OPENAI_MODEL_ID)
    with pytest.raises(PlanBlocked, match="invalid_plan_output"):
        asyncio.run(invoke(case))
    assert len(wire.sent) == 1 and not case.accepted
    assert query(ledger, "SELECT amount,pending FROM open_reservations") == [(HOLD, 1)]
    assert case.tracker.summary().estimated_cost_usd is None


@pytest.mark.parametrize("stage", ["prepare", "start"])
def test_queued_owner_cannot_cancel_another_sender(ledger, wire, stage, monkeypatch):
    case = example(ledger)
    owner = []
    original = llm.create_openai_model

    def competing_prepare(**kwargs):
        hold = move(ledger, case.data, "prepare").reservation
        if stage == "start":
            hold = move(ledger, case.data, "start", hold).reservation
        owner.append(hold)
        return original(**kwargs)

    monkeypatch.setattr(llm, "create_openai_model", competing_prepare)
    with pytest.raises(PlanBlocked, match="inspect_original"):
        asyncio.run(invoke(case))
    assert not wire.sent and not case.accepted
    assert query(ledger, "SELECT attempt,amount FROM open_reservations") == [
        (owner[0].attempt_id.hex, HOLD)
    ]
    assert ledger.withdraw(case.data.evidence.call, attempt_id=owner[0].attempt_id)


def test_recipient_rechecked_after_dispatch_wait(ledger, wire):
    case = example(ledger)
    checked = False
    allowed = True

    def verify(snapshot, texts, body):
        nonlocal checked
        if body is not None:
            checked = True
        return allowed

    async def change():
        nonlocal allowed
        if checked:
            allowed = False

    case.binding = replace(case.binding, allow_input=verify)
    with pytest.raises(PlanBlocked, match="invalid_plan_input"):
        asyncio.run(
            gateway.invoke(
                role=case.role,
                context=case.tracker,
                messages=case.messages,
                tools=case.binding,
                budget=WaitBudget(verify_input=change),
            )
        )
    assert not wire.sent and not case.accepted and case.tracker.summary() is None
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert not query(ledger, "SELECT * FROM spend WHERE amount<>0")


def test_cancellation_wins_over_late_admission_denial(ledger, wire):
    case = example(ledger)

    async def run():
        loop = asyncio.get_running_loop()
        checking = asyncio.Event()
        finish = Event()
        first = True

        def read():
            nonlocal first
            if first:
                first = False
                return case.data
            loop.call_soon_threadsafe(checking.set)
            assert finish.wait(timeout=5)
            e = case.data.evidence.model_copy(update={"authorized": False})
            return case.data.model_copy(update={"evidence": e})

        case.binding = replace(case.binding, read=read)
        task = asyncio.create_task(invoke(case))
        try:
            await asyncio.wait_for(checking.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert not wire.sent and not case.accepted
    assert not query(ledger, "SELECT * FROM open_reservations")


@pytest.mark.parametrize("cause", ["unknown", "price", "exhausted"])
def test_cost_unknown_is_not_cost_exhausted(ledger, wire, monkeypatch, cause):
    case = example(ledger)
    if cause == "price":
        monkeypatch.delitem(PRICES, ("openai", LUNA_MODEL_ID))
    else:
        e = case.data.evidence.model_copy(
            update={"cost_available": False if cause == "exhausted" else None}
        )
        case.data = case.data.model_copy(update={"evidence": e})
    if cause == "exhausted":
        with pytest.raises(budget.BudgetExceeded, match="cost"):
            asyncio.run(invoke(case))
    else:
        with pytest.raises(PlanBlocked) as blocked:
            asyncio.run(invoke(case))
        assert blocked.value.action == "hold"
    assert not case.accepted and not wire.sent
