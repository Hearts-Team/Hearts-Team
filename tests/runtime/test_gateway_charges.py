"""429를 낸 원 시도의 보류와 별도 정산을 로컬 원장 하나에서 대조한다."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError

from app.core import budget, key_usage
from app.core.budget import NANO, BudgetExceeded, VerifiedCharge
from app.core.config import OPENAI_MODEL_ID
from app.core.key_usage import UsageLedger
from app.core.llm_recovery import Failure, classify
from app.core.quota import QuotaManager, QuotaSubject
from app.core.usage import UsageTracker, track_request, transmission, using


def test_access_error_with_http_429_cannot_enable_retry_or_confirm_cost():
    error = ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 429}},
        "Converse",
    )
    assert classify(error) is Failure.ACCESS and not classify(error).retryable
    tracker = UsageTracker()
    with pytest.raises(ClientError), track_request("region", "model", tracker=tracker) as reply:
        reply.observe(SimpleNamespace(usage_metadata={"input_tokens": 5, "output_tokens": 1}))
        raise error
    summary = tracker.summary()
    assert summary.total_requests == 1 and summary.retries == 0
    assert summary.input_tokens is None and summary.estimated_cost_usd is None


def test_activating_daily_limits_does_not_confirm_an_old_429(budget_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_DAILY_USD", raising=False)
    monkeypatch.delenv("HEARTS_LLM_BACKGROUND_USD", raising=False)
    end = datetime.now(budget.KST) + timedelta(hours=1)
    receipt = uuid4()
    quotas = QuotaManager(
        charge_lookup=lambda attempt: VerifiedCharge(attempt, receipt, 6, end, end)
    )
    hold = asyncio.run(quotas.reserve(None, run_id=uuid4(), background=True, amount=10))
    hold.settle(None)
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "2")
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "1")
    for row in quotas.daily_budgets([None, "background"]).values():
        assert (row.reserved_usd, row.spent_usd) == (10 / NANO, 0)
    assert asyncio.run(quotas.reconcile(hold.attempt_id))
    for row in quotas.daily_budgets([None, "background"]).values():
        assert (row.reserved_usd, row.spent_usd) == (0, 6 / NANO)


def test_late_receipts_replace_only_the_original_hold(budget_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.5")
    now = datetime(2030, 4, 1, 23, 59, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    monkeypatch.setattr(key_usage, "today", lambda: now.date())
    key = uuid4()
    tracker = UsageTracker(quota_subject=QuotaSubject.key(key))
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=128)

    async def send():
        with using(tracker), pytest.raises(ClientError):
            async with transmission(model, [], {}) as (_, response):
                # 빈 조각과 함께 온 임시 사용량은 무과금 증빙이 아니다.
                response.observe(
                    SimpleNamespace(
                        content="", usage_metadata={"input_tokens": 0, "output_tokens": 0}
                    )
                )
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "ConverseStream")
        with closing(sqlite3.connect(budget_path)) as db:
            attempt, amount = db.execute(
                "SELECT attempt, amount FROM open_reservations WHERE pending=1 ORDER BY rowid DESC"
            ).fetchone()
            return UUID(attempt), amount

    with closing(UsageLedger()) as meter:
        tracker.meter = meter, key
        a, held = asyncio.run(send())
        b, other = asyncio.run(send())
        assert a != b and held == other > 0
        assert tracker.summary().estimated_cost_usd is None
        assert meter.report(1, key)[0].total.unpriced_requests == 2
        run = f"run:{tracker.run_id}"

        def balances(expected, pending):
            with closing(sqlite3.connect(budget_path)) as db:
                rows = dict(db.execute("SELECT bucket, amount FROM spend"))
                assert set(rows) == {run, "daily:2030-04-01", f"key_daily:2030-04-01:{key.hex}"}
                assert set(rows.values()) == {expected}
                assert db.execute("SELECT amount FROM daily_holds").fetchall() == [(pending,)] * 2

        now += timedelta(minutes=2)
        end = now + timedelta(hours=1)
        actual = held + 7
        paid = VerifiedCharge(a, uuid4(), actual, end, end)

        async def reconcile(attempt, proof):
            # 별도 프로세스에서 원장만 다시 열어도 호출자가 귀속 대상을 바꿀 수 없다.
            return await QuotaManager(charge_lookup=lambda _: proof).reconcile(attempt)

        assert not asyncio.run(QuotaManager().reconcile(a))
        for bad in (
            None,
            replace(paid, attempt_id=b),
            replace(paid, retain_until=now),
            replace(paid, settle_until=now),
            replace(paid, amount_nano=False),
            replace(paid, amount_nano=-1),
        ):
            assert not asyncio.run(reconcile(a, bad))
        balances(2 * held, 2 * held)

        async def compete():
            return await asyncio.gather(reconcile(a, paid), reconcile(a, paid))

        assert sorted(asyncio.run(compete())) == [False, True]
        assert not asyncio.run(reconcile(a, replace(paid, receipt_id=uuid4(), amount_nano=0)))
        assert not asyncio.run(reconcile(b, replace(paid, attempt_id=b)))
        balances(actual + held, held)
        total = meter.report(2, key)[0].total
        assert total.estimated_cost_usd is None and total.known_cost_usd == actual / NANO
        assert total.unpriced_requests == 1

        free = VerifiedCharge(b, uuid4(), 0, end, end)
        assert asyncio.run(reconcile(b, free))
        assert not asyncio.run(reconcile(b, free))
        balances(actual, 0)
        total = meter.report(2, key)[0].total
        assert total.requests == total.missing_usage_requests == 2
        assert total.unpriced_requests == 0 and total.estimated_cost_usd == actual / NANO
        assert total.cache_savings_usd is None
        assert meter.report(1, key)[0].total.requests == 0


def test_unverified_release_and_failed_charge_cannot_free_a_pending_hold(budget_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    now = datetime.now(budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    run = uuid4()
    hold = asyncio.run(QuotaManager().reserve(None, run_id=run, amount=10))
    hold.settle(None)
    hold.settle(0)
    now += timedelta(hours=73)
    other = asyncio.run(QuotaManager().reserve(None, run_id=run, amount=10))
    end = now + timedelta(hours=1)
    receipt = VerifiedCharge(hold.attempt_id, uuid4(), 6, end, end)
    quotas = QuotaManager(charge_lookup=lambda _: receipt)
    with closing(sqlite3.connect(budget_path)) as db:
        db.execute(
            "CREATE TRIGGER fail BEFORE UPDATE ON spend BEGIN SELECT RAISE(ABORT, 'offline'); END"
        )
        with pytest.raises(BudgetExceeded, match="ledger_unavailable"):
            asyncio.run(quotas.reconcile(hold.attempt_id))
        assert db.execute("SELECT count(*) FROM settled_receipts").fetchone() == (0,)
        assert dict(db.execute("SELECT bucket,amount FROM spend"))[f"run:{run}"] == 20
        assert dict(db.execute("SELECT bucket,amount FROM daily_holds"))[f"daily:{hold.day}"] == 10
        db.execute("DROP TRIGGER fail")
        assert asyncio.run(quotas.reconcile(hold.attempt_id))
        assert dict(db.execute("SELECT bucket,amount FROM spend"))[f"run:{run}"] == 16
        assert dict(db.execute("SELECT bucket,amount FROM daily_holds"))[f"daily:{other.day}"] == 10


def test_receipt_cannot_be_reassigned_in_the_last_fraction_of_a_second(budget_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    now = datetime(2030, 4, 1, 12, 0, 0, 100_000, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    run = uuid4()
    receipt = uuid4()
    end = now.replace(microsecond=900_000)
    quotas = QuotaManager(
        charge_lookup=lambda attempt: VerifiedCharge(attempt, receipt, 6, end, end)
    )

    def pending():
        hold = asyncio.run(quotas.reserve(None, run_id=run, amount=10))
        hold.settle(None)
        return hold.attempt_id

    a = pending()
    assert asyncio.run(quotas.reconcile(a))
    now += timedelta(milliseconds=100)
    b = pending()
    assert not asyncio.run(quotas.reconcile(b))
    with closing(sqlite3.connect(budget_path)) as db:
        assert dict(db.execute("SELECT bucket,amount FROM spend"))[f"run:{run}"] == 16
        now = end
        pending()
        assert db.execute("SELECT count(*) FROM settled_receipts").fetchone() == (0,)


def test_unpriced_meter_failure_keeps_only_the_failed_send_reconcilable(
    budget_path, monkeypatch, run_logs
):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    key, run = uuid4(), uuid4()
    now = datetime.now(budget.KST)
    end = now + timedelta(hours=1)
    receipt = uuid4()
    quotas = QuotaManager(
        charge_lookup=lambda attempt: VerifiedCharge(attempt, receipt, 6, end, end)
    )
    tracker = UsageTracker(run_id=run, quotas=quotas)
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=128)

    async def send():
        with using(tracker), pytest.raises(ClientError):
            async with transmission(model, [], {}):
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 429}}, "Converse")

    with closing(UsageLedger()) as meter, closing(sqlite3.connect(budget_path)) as db:
        tracker.meter = meter, key
        other = asyncio.run(quotas.reserve(None, run_id=run, amount=10))
        key_usage.KeyUsage(key, "openai", OPENAI_MODEL_ID, key_usage.Counts()).write(db, now.date())
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON daily_usage BEGIN SELECT RAISE(ABORT, 'offline'); END"
        )
        db.commit()
        asyncio.run(send())
        assert meter.report(1, key)[0].total.requests == 0
        assert any(r.get("error_code") == "ledger_unavailable" for r in run_logs())
        db.execute("DROP TRIGGER fail")
        assert not asyncio.run(quotas.reconcile(other.attempt_id))
        ((attempt,),) = db.execute(
            "SELECT attempt FROM open_reservations WHERE attempt<>?", (other.attempt_id.hex,)
        )
        assert asyncio.run(quotas.reconcile(UUID(attempt)))
        assert not asyncio.run(quotas.reconcile(UUID(attempt)))
        total = meter.report(1, key)[0].total
        assert total.requests == total.missing_usage_requests == 1
        assert total.known_cost_usd == 6 / NANO
        assert dict(db.execute("SELECT bucket,amount FROM spend"))[f"run:{run}"] == 16
