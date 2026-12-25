"""원문과 SSE 없이 실행 순서, 재개, 호출 및 비용을 재구성한다."""

import asyncio
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.contracts import ApprovalStatus, Scope
from app.core import gateway
from app.core.budget import BudgetExceeded
from app.core.config import OPENAI_MODEL_ID, ModelRole
from app.core.logging import RunLog, log_key_id, logger
from app.core.usage import UsageTracker, transmission
from app.runtime import runs
from tools.log_usage import aggregate

from .test_approval import Bank, call, script, use
from .test_approval import reopen as reopen

PRIVATE = "synthetic-sensitive-fixture"
MODEL = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=100)


def messages(caplog):
    return [r.getMessage() for r in caplog.records if r.name == logger.name]


def test_concurrent_cancel_and_approval_restore(reopen, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setenv("HEARTS_LOG_KEY_ID", "1")
    keys = [log_key_id(uuid4()), log_key_id(uuid4())]
    model, bank = script(), Bank()
    use(monkeypatch, model, bank.spec())
    calls = []

    async def scenario():
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        started = asyncio.Event()

        async def reply(history):
            async with transmission(MODEL, history, {}) as (_, response):
                if history[-1].text == PRIVATE + "-cancel":
                    calls.append("cancel")
                    started.set()
                    await asyncio.Future()
                await started.wait()
                calls.append("approve")
                response.observe(
                    SimpleNamespace(usage_metadata={"input_tokens": 10, "output_tokens": 2})
                )
                if history[-1].type == "tool":
                    return AIMessage(content=PRIVATE)
                return AIMessage(content="", tool_calls=[call(id=PRIVATE, amount=17, memo=PRIVATE)])

        model.ainvoke.side_effect = reply
        async with reopen() as storage:
            a = runs.Run(PRIVATE + "-cancel", "mock", scope, storage=storage, log_key_id=keys[0])
            b = runs.Run(PRIVATE, "mock", scope, storage=storage, log_key_id=keys[1])
            await asyncio.wait_for(b.worker, 5)
            assert b.waiting and not a.worker.done()
            await asyncio.gather(a.cancel(), b.suspend())
        async with reopen() as storage:
            recovered = await runs.restore_runs(storage, None)
            assert a.id not in recovered
            resumed = recovered[b.id]
            assert resumed.decide(ApprovalStatus.APPROVED)
            await resumed.worker
            assert len(bank.sent) == 1 and resumed.result.status == "completed"
            assert resumed.summary.bedrock.total_requests == 2
            assert "key_id" not in str(resumed.events) + str(resumed.view())
        return str(a.id), str(b.id)

    cancelled, completed = asyncio.run(scenario())
    lines = messages(caplog)
    assert lines and PRIVATE not in "".join(lines)
    rows = [json.loads(line) for line in lines]
    assert {r["run_id"] for r in rows} == {cancelled, completed}
    for run_id, key in zip((cancelled, completed), keys, strict=True):
        events = [r for r in rows if r["run_id"] == run_id]
        assert [r["sequence"] for r in events] == list(range(1, len(events) + 1))
        assert {r["key_id"] for r in events} == {str(key)}
        flow = [(r["stage"], r["status"]) for r in events if r["stage"] in {"task", "approval"}]
        if run_id == cancelled:
            assert flow == [("task", "started"), ("task", "cancelled")]
        else:
            assert flow == [
                ("task", "started"),
                ("approval", "waiting"),
                ("task", "suspended"),
                ("task", "restored"),
                ("approval", "approved"),
                ("task", "resumed"),
                ("task", "completed"),
            ]
            assert len({r["call_id"] for r in events if r["stage"] == "approval"}) == 1
            assert len({r["segment_id"] for r in events}) == 2
            approval_id = next(r["call_id"] for r in events if r["stage"] == "approval")
            assert {r["parent_call_id"] for r in events if r["stage"] == "tool"} == {approval_id}
        parents = {r["call_id"] for r in events if r["stage"] == "model"}
        assert all(r["parent_call_id"] in parents for r in events if r["stage"] == "llm")

    # 같은 구간이 두 번 입력되어도 실제 전송만 집계한다.
    reports = {r["key_id"]: r for r in aggregate(lines + lines)}
    a, b = (reports[str(key)] for key in keys)
    assert a["requests"] == calls.count("cancel") == 1
    assert a["input_tokens"] is a["estimated_cost_usd"] is None
    assert a["missing_usage"] == a["missing_cost"] == 1
    assert b["requests"] == calls.count("approve") == 2
    assert (b["input_tokens"], b["output_tokens"], b["estimated_cost_usd"]) == (20, 4, 0.00004)


def test_closed_schema_and_key_opt_in(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.delenv("HEARTS_LOG_KEY_ID", raising=False)
    assert log_key_id(uuid4()) is None
    log = RunLog(uuid4(), uuid4(), key_id=uuid4())
    log.event("tool", "failed", model_id=PRIVATE, tool_name=PRIVATE, error_code=PRIVATE)
    RunLog(uuid4(), PRIVATE).event("task", "started")
    log.event("model", "started", prompt=PRIVATE)
    log.event("task", PRIVATE)
    log.event("tool", "started", call_id=PRIVATE)
    log.event("llm", "completed", input_tokens=PRIVATE)
    assert PRIVATE not in caplog.text
    (row,) = [json.loads(line) for line in messages(caplog)]
    assert row["tool_name"] == row["error_code"] == row["model_id"] == "other"
    assert "key_id" not in row
    assert not aggregate([PRIVATE, '{"schema":"other"}', *messages(caplog)])


def test_denied_before_send_and_unknown_price(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=logger.name)
    tracker = UsageTracker()

    async def scenario():
        with gateway.step(ModelRole.MEMORY_SELECT, tracker):
            async with transmission(MODEL, [], {}) as (_, response):
                response.observe(
                    SimpleNamespace(
                        usage_metadata={
                            "input_tokens": 4,
                            "output_tokens": 1,
                            "input_token_details": {"cache_read": 1},
                        }
                    )
                )
        monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
        monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", "/unused")
        unknown = SimpleNamespace(region_name="test", model_id=PRIVATE, max_tokens=10)
        with gateway.step(ModelRole.AGENT, tracker), pytest.raises(BudgetExceeded):
            async with transmission(unknown, [], {}):
                pytest.fail("전송 전에 중단해야 합니다.")

    asyncio.run(scenario())
    lines = messages(caplog)
    assert PRIVATE not in "".join(lines)
    deferred = json.loads(lines[-1])
    assert deferred["attempt"] == 0 and deferred["status"] == "deferred"
    (report,) = aggregate(["INFO: " + line for line in lines])
    assert report["requests_by_role"] == {"memory_select": 1}
    assert report["input_tokens"] == 4 and report["estimated_cost_usd"] == 0.00000805
    assert report["estimated_cost_usd"] == tracker.summary().estimated_cost_usd


def test_logger_failure_never_retries_or_raises(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(logger, "log", broken)
    log = RunLog(uuid4(), uuid4())
    with log.phase("memory"):
        log.event("model", "completed")
    with pytest.raises(ValueError, match="original"), log.phase("memory"):
        raise ValueError("original")


def test_overlapping_attempts_keep_send_order_and_charge_once(caplog):
    caplog.set_level(logging.INFO, logger=logger.name)
    tracker = UsageTracker()

    async def scenario():
        first = asyncio.Event()
        second = asyncio.Event()

        async def send(index):
            if index == 2:
                await first.wait()
            async with transmission(MODEL, [], {}) as (_, response):
                if index == 1:
                    first.set()
                    await second.wait()
                response.observe(
                    SimpleNamespace(usage_metadata={"input_tokens": index, "output_tokens": 1})
                )
            if index == 2:
                second.set()

        with gateway.step(ModelRole.AGENT, tracker):
            await asyncio.wait_for(asyncio.gather(send(1), send(2)), timeout=3)

    asyncio.run(scenario())
    lines = messages(caplog)
    assert [json.loads(line)["attempt"] for line in lines] == [2, 1]
    (report,) = aggregate(lines)
    assert report["requests"] == tracker.summary().total_requests == 2
    assert report["estimated_cost_usd"] == tracker.summary().estimated_cost_usd


def test_log_phase_reuses_batch_and_restores_after_failure(run_logs):
    from app.core.usage import active_usage, log_phase

    async def scenario():
        with log_phase("scheduler", background=True) as batch:
            assert batch.background
            with pytest.raises(ValueError, match=PRIVATE), log_phase("collect"):
                raise ValueError(PRIVATE)
            with log_phase("mail_classify") as current:
                assert current is batch
                with gateway.step(ModelRole.MAIL_CLASSIFY):
                    async with transmission(MODEL, [], {}) as (_, response):
                        response.observe(
                            SimpleNamespace(usage_metadata={"input_tokens": 4, "output_tokens": 2})
                        )
            assert active_usage.get() is batch
            assert batch.summary().total_requests == 1
        assert active_usage.get() is None

    asyncio.run(scenario())
    events = run_logs()
    assert len({r["run_id"] for r in events}) == 1 and PRIVATE not in str(events)
    batch, read, failed, classify, model, end, done = events
    assert failed["call_id"] == read["call_id"] and failed["status"] == "failed"
    assert read["parent_call_id"] == classify["parent_call_id"] == batch["call_id"]
    assert model["parent_call_id"] == classify["call_id"] == end["call_id"]
    assert done["call_id"] == batch["call_id"] and "parent_call_id" not in done
