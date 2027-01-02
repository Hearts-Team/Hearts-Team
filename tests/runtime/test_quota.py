"""계정·요금제 연동 지점을 임시 원장과 가짜 요금제로 검증한다."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core import budget
from app.core.budget import NANO, BudgetExceeded, VerifiedCharge
from app.core.config import OPENAI_MODEL_ID
from app.core.key_usage import UsageLedger, usage_id
from app.core.quota import QuotaManager, QuotaSubject
from app.core.usage import UsageTracker, transmission, using


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "quota.sqlite"
    for name in ("RUN_USD", "DAILY_USD", "BACKGROUND_USD", "KEY_DAILY_USD", "KEY_DAILY_OVERRIDES"):
        monkeypatch.delenv("HEARTS_LLM_" + name, raising=False)
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    return path


@pytest.mark.parametrize("owner", [None, "unknown"])
def test_unresolved_key_owner_blocks_reservations_and_reports(ledger, monkeypatch, owner):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    subject = QuotaSubject.key(uuid4())
    manager = QuotaManager(person_of=lambda _: owner)
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        asyncio.run(manager.reserve(subject, run_id=uuid4(), amount=1))
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        manager.daily_budgets([subject])


def test_daily_report_reads_each_shared_limit_once_per_transaction(ledger, monkeypatch):
    owner, special_id = uuid4(), uuid4()
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_OVERRIDES", json.dumps({str(special_id): "2"}))
    manager = QuotaManager(person_of=lambda _: owner)
    first, second = QuotaSubject.key(uuid4()), QuotaSubject.key(uuid4())
    special = QuotaSubject.key(usage_id(special_id))
    reads = Mock(wraps=budget._balance)
    monkeypatch.setattr(budget, "_balance", reads)

    rows = manager.daily_budgets([first, second, special])
    assert reads.call_count == 2
    assert rows[first] == rows[second] and rows[first].remaining_usd == 1
    assert rows[special].remaining_usd == 2

    asyncio.run(manager.reserve(first, run_id=uuid4(), amount=NANO))
    rows = manager.daily_budgets([second, special])
    assert rows[second].remaining_usd == 0 and rows[special].remaining_usd == 1


def test_late_receipt_updates_the_shared_balance_after_key_rotation(ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    owner = uuid4()
    first, second = QuotaSubject.key(uuid4()), QuotaSubject.key(uuid4())
    receipts = {}
    manager = QuotaManager(person_of=lambda _: owner, charge_lookup=receipts.get)

    async def scenario():
        run = uuid4()
        original = await manager.reserve(first, run_id=run, amount=NANO)
        hold, _ = await manager.start(
            original, first, run_id=run, amount=lambda: NANO, background=False
        )
        await manager.settle(hold, None)
        with pytest.raises(BudgetExceeded, match="user_daily"):
            await manager.reserve(second, run_id=uuid4(), amount=1)
        until = datetime.now(UTC) + timedelta(hours=1)
        receipts[hold.attempt_id] = VerifiedCharge(
            hold.attempt_id, uuid4(), NANO // 2, until, until
        )
        assert await manager.reconcile(hold.attempt_id)
        assert not await manager.reconcile(hold.attempt_id)

    asyncio.run(scenario())
    rows = manager.daily_budgets([first, second])
    assert rows[first] == rows[second]
    assert rows[first].spent_usd == rows[first].remaining_usd == 0.5


def test_plan_change_keeps_spending_across_runs_and_isolates_same_plan_users(ledger):
    user_id, other_id = uuid4(), uuid4()
    user, other = QuotaSubject.user(user_id), QuotaSubject.user(other_id)
    limits = {user_id: NANO, other_id: NANO}
    plans = Mock()
    plans.daily_limit_nano.side_effect = limits.__getitem__
    manager = QuotaManager(plans=plans)

    async def scenario():
        first = await manager.reserve(user, run_id=uuid4(), amount=500_000_000)
        assert not await manager.settle(first, 500_000_000)
        second = await manager.reserve(user, run_id=uuid4(), amount=300_000_000)
        (alert,) = await manager.settle(second, 300_000_000)
        assert (alert.scope, alert.status) == ("user", "warning")
        with pytest.raises(BudgetExceeded, match="user_daily"):
            await manager.reserve(user, run_id=uuid4(), amount=200_000_001)
        limits[user_id] = 2 * NANO
        last = await manager.reserve(user, run_id=uuid4(), amount=1_200_000_000)
        (alert,) = await manager.settle(last, 1_200_000_000)
        assert (alert.scope, alert.status) == ("user", "exhausted")

    asyncio.run(scenario())
    rows = manager.daily_budgets([user, other])
    assert rows[user].spent_usd == rows[user].limit_usd == 2
    assert rows[other].remaining_usd == 1
    data = ledger.read_bytes()
    for value in (user_id.bytes, user_id.hex.encode(), str(user_id).encode()):
        assert value not in data


def test_user_and_key_share_only_server_cap_even_with_the_same_uuid(ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1.50")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    identity = uuid4()
    user, key = QuotaSubject.user(identity), QuotaSubject.key(identity)
    plans = Mock()
    plans.daily_limit_nano.return_value = NANO
    manager = QuotaManager(plans=plans)

    async def scenario():
        first = await manager.reserve(user, run_id=uuid4(), amount=600_000_000)
        with pytest.raises(BudgetExceeded, match="user_daily"):
            await manager.reserve(user, run_id=uuid4(), amount=600_000_000)
        # 거절된 예약은 서버 잔액을 차감하지 않고, 같은 UUID의 키는 독립된 한도를 쓴다.
        second = await manager.reserve(key, run_id=uuid4(), amount=900_000_000)
        with pytest.raises(BudgetExceeded, match="^daily$"):
            await manager.reserve(user, run_id=uuid4(), amount=1)
        await manager.settle(first, 600_000_000)
        await manager.settle(second, 900_000_000)

    asyncio.run(scenario())
    rows = manager.daily_budgets([user, key, None])
    assert rows[None].spent_usd == 1.50
    assert rows[user].spent_usd == 0.60 and rows[key].spent_usd == 0.90
    assert all(row.reserved_usd == 0 for row in rows.values())


@pytest.mark.parametrize("invalid", [None, True, -1])
def test_invalid_plan_never_grants_unlimited_usage(ledger, invalid):
    user = QuotaSubject.user(uuid4())
    plans = Mock()
    plans.daily_limit_nano.return_value = invalid
    manager = QuotaManager(plans=plans)
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        asyncio.run(manager.reserve(user, run_id=uuid4(), amount=1))


def test_missing_or_failed_provider_blocks_sends_and_reports_without_leaking(ledger):
    user_id = uuid4()
    user = QuotaSubject.user(user_id)
    plans = Mock()
    plans.daily_limit_nano.side_effect = RuntimeError(str(user_id))
    manager = QuotaManager(plans=plans)
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        asyncio.run(manager.reserve(user, run_id=uuid4(), amount=1))
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        manager.daily_budgets([user])
    with pytest.raises(BudgetExceeded, match="^policy_unavailable$"):
        asyncio.run(QuotaManager().reserve(user, run_id=uuid4(), amount=1))


def test_gateway_shares_one_account_quota_and_keeps_key_metrics_separate(ledger, run_logs):
    subject = QuotaSubject.user(uuid4())
    provider = Mock()
    provider.daily_limit_nano.return_value = 10_000_000
    manager = QuotaManager(plans=provider)
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=100)
    metrics = UsageLedger()
    first, second = uuid4(), uuid4()

    async def send(key, tokens):
        tracker = UsageTracker(quotas=manager, quota_subject=subject)
        tracker.meter = metrics, key
        with using(tracker):
            async with transmission(model, [], {}) as (_, response):
                response.usage = dict(input_tokens=tokens, output_tokens=0)
        return tracker

    async def scenario():
        await send(first, 4000)
        warning = await send(second, 4000)
        assert [(a.scope, a.status) for a in warning.budget_alerts] == [("user", "warning")]
        final = await send(first, 2000)
        assert final.budget_alerts[0].status == "exhausted"
        with pytest.raises(BudgetExceeded, match="user_daily"):
            await send(second, 1)
        return final.snapshot()

    try:
        snapshot = asyncio.run(scenario())
        assert metrics.report(1, first)[0].total.input_tokens == 6000
        assert metrics.report(1, second)[0].total.input_tokens == 4000
    finally:
        metrics.close()
    assert manager.daily_budgets([subject])[subject].remaining_usd == 0
    assert any(row.get("error_code") == "user_daily" for row in run_logs())
    for value in (str(subject.id), subject.id.hex):
        assert value not in str(snapshot) and value not in str(run_logs())


def test_cancel_during_plan_lookup_refunds_untransmitted_reservation(ledger):
    loop_thread = get_ident()
    ready, resume = Event(), Event()

    class Plans:
        def daily_limit_nano(self, user_id):
            ready.set()
            assert get_ident() != loop_thread and resume.wait(timeout=3)
            return NANO

    subject = QuotaSubject.user(uuid4())
    manager = QuotaManager(plans=Plans())

    async def scenario():
        task = asyncio.create_task(manager.reserve(subject, run_id=uuid4(), amount=NANO))
        try:
            assert await asyncio.to_thread(ready.wait, 3)
            task.cancel()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await asyncio.to_thread(manager.daily_budgets, [subject])

    row = asyncio.run(scenario())[subject]
    assert row.reserved_usd == row.spent_usd == 0
