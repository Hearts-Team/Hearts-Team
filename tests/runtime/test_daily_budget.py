"""일별 LLM 비용 예약과 정산. 외부 모델이나 사용자 데이터가 필요 없다."""

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from app.core import budget
from app.core.budget import NANO, BudgetExceeded, Reservation
from app.core.config import OPENAI_MODEL_ID
from app.core.key_usage import usage_id
from app.core.quota import QuotaManager, QuotaSettings, QuotaSubject
from app.core.usage import UsageTracker, transmission, using


@pytest.fixture
def key(budget_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "2")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    return uuid4()


def test_override_parsing_rejects_duplicates_and_invalid_amounts(key, monkeypatch):
    name = "HEARTS_LLM_KEY_DAILY_OVERRIDES"
    for raw in (
        "[]",
        '{"invalid-key": 1}',
        f'{{"{key}": 1, "{key.hex}": 2}}',
        *(json.dumps({str(key): value}) for value in (None, True, -1, "0.0000000001")),
    ):
        monkeypatch.setenv(name, raw)
        with pytest.raises(ValueError, match=name) as error:
            QuotaSettings.load()
        assert str(key) not in str(error.value)
    monkeypatch.setenv(name, json.dumps({str(key): 0}))
    limits = QuotaSettings.load()
    assert limits.for_key(usage_id(key)) == 0
    assert QuotaManager().daily_budgets([None])[None].limit_usd == 2
    assert limits.for_key(uuid4()) == NANO
    with pytest.raises(BudgetExceeded, match="key_daily") as error:
        asyncio.run(
            QuotaManager().reserve(QuotaSubject.key(usage_id(key)), run_id=uuid4(), amount=1)
        )
    assert error.value.alert.status == "exhausted"


def test_simultaneous_key_reservations_roll_back_server_debit_and_warn_once(key):
    quotas = QuotaManager()
    subject = QuotaSubject.key(key)

    async def compete():
        return await asyncio.gather(
            *(quotas.reserve(subject, run_id=uuid4(), amount=600_000_000) for _ in range(2)),
            return_exceptions=True,
        )

    results = asyncio.run(compete())
    (first,) = [item for item in results if isinstance(item, Reservation)]
    (denied,) = [item for item in results if isinstance(item, BudgetExceeded)]
    assert denied.alert.scope == "key" and denied.alert.status == "insufficient"
    second = asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=400_000_000))
    # 두 예약이 100%를 차지해도 아직 사용한 금액은 없다.
    for row in quotas.daily_budgets([subject, None]).values():
        assert row.reserved_usd == 1 and row.spent_usd == 0 and row.status == "ok"
    assert not first.settle(550_000_000)
    (alert,) = second.settle(250_000_000)
    assert alert.scope == "key" and alert.status == "warning"
    assert not asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=1)).settle(1)
    assert quotas.daily_budgets([subject])[subject].remaining_usd == 0.199999999


@pytest.mark.parametrize("change", ["none", "overspent", "stuck"])
def test_final_balance_check_waits_briefly_for_another_ledger_write(
    key, budget_path, monkeypatch, change
):
    """새 파일의 설명 요청이 비용을 예약하는 순간에도 답변 요청을 보낸다."""
    monkeypatch.setattr(budget, "FINAL_READ_WAIT", 0.05 if change == "stuck" else 5)
    hold, _ = asyncio.run(
        QuotaManager().start(
            None,
            QuotaSubject.key(key),
            run_id=uuid4(),
            amount=lambda: 100_000_000,
            background=False,
        )
    )
    with (
        ThreadPoolExecutor(1) as pool,
        closing(sqlite3.connect(budget_path, isolation_level=None)) as writer,
    ):
        writer.execute("BEGIN EXCLUSIVE")
        checking = pool.submit(hold.confirm_balance)
        if change == "stuck":
            with pytest.raises(BudgetExceeded, match="ledger_unavailable"):
                checking.result(timeout=10)
            writer.execute("ROLLBACK")
            return
        with pytest.raises(TimeoutError):
            checking.result(timeout=0.2)
        if change == "overspent":
            writer.execute("UPDATE spend SET amount = amount + ?", (2 * NANO,))
        writer.execute("COMMIT")
        if change == "overspent":
            # 기다린 뒤에는 새로 확정된 금액으로 판단한다.
            with pytest.raises(BudgetExceeded, match="daily"):
                checking.result(timeout=10)
        else:
            checking.result(timeout=10)


def test_midnight_settlement_and_restored_warnings(key, monkeypatch):
    now = datetime(2030, 1, 1, 23, 59, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    monkeypatch.setattr("app.core.usage.today", lambda: now.date())
    tracker = UsageTracker()
    quotas = QuotaManager()
    subject = QuotaSubject.key(key)
    first = asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=NANO))
    (warning,) = first.settle(800_000_000)
    tracker.add_alert(warning, first.day)
    saved = tracker.snapshot()
    assert UsageTracker(saved).budget_alerts == (warning,)
    last = asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=200_000_000))
    now += timedelta(minutes=1)
    (old,) = last.settle(200_000_000)
    tracker.add_alert(old, last.day)
    assert tracker.budget_alerts == UsageTracker(saved).budget_alerts == ()
    assert quotas.daily_budgets([subject])[subject].remaining_usd == 1
    assert quotas.daily_budgets([None])[None].remaining_usd == 2


def test_background_holds_and_limits_are_independent_of_key_usage(key, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "1")
    quotas = QuotaManager()

    async def reserve(amount):
        return await quotas.reserve(None, run_id=uuid4(), amount=amount, background=True)

    # 기존 백그라운드 한도는 관리자 화면에서만 경고하고 실행에는 노출하지 않는다.
    first = asyncio.run(reserve(NANO))
    assert first.settle(800_000_000) == []
    pending = asyncio.run(reserve(200_000_000))
    asyncio.run(quotas.settle(pending, None))
    row = quotas.daily_budgets(["background"])["background"]
    assert (row.spent_usd, row.reserved_usd, row.remaining_usd) == (0.8, 0.2, 0)
    assert row.status == "warning"
    with pytest.raises(BudgetExceeded, match="^background$") as denied:
        asyncio.run(reserve(1))
    assert denied.value.alert is None
    assert quotas.daily_budgets([None])[None].remaining_usd == 1

    end = datetime.now(budget.KST) + timedelta(hours=1)
    receipt = budget.VerifiedCharge(pending.attempt_id, uuid4(), 200_000_000, end, end)
    assert asyncio.run(QuotaManager(charge_lookup=lambda _: receipt).reconcile(pending.attempt_id))
    assert quotas.daily_budgets(["background"])["background"].status == "exhausted"
    personal = asyncio.run(quotas.reserve(QuotaSubject.key(key), run_id=uuid4(), amount=1))
    assert personal.settle(1) == []


def test_rejected_unknown_and_unkeyed_sends(key, monkeypatch):
    monkeypatch.delenv("HEARTS_LLM_DAILY_USD")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.01")
    quotas = QuotaManager()
    subject = QuotaSubject.key(key)
    tracker = UsageTracker(quotas=quotas, quota_subject=subject)
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=1024)

    async def send():
        with using(UsageTracker(background=True)):
            async with transmission(
                SimpleNamespace(region_name="test", model_id="unpriced"), [], {}
            ):
                pass
        with using(tracker):
            with pytest.raises(ClientError):
                async with transmission(model, [], {}):
                    raise ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
            assert quotas.daily_budgets([subject])[subject].reserved_usd > 0.005
            with pytest.raises(BudgetExceeded, match="key_daily"):
                async with transmission(model, [], {}):
                    pytest.fail("잔액을 초과한 요청을 전송했습니다.")

    asyncio.run(send())
    assert tracker.budget_alerts[0].status == "insufficient"
    row = quotas.daily_budgets([subject])[subject]
    assert row.spent_usd == 0 and row.reserved_usd > 0.005
    assert row.status == "ok"


def test_threshold_is_logged_once_and_visible_after_insufficient_balance(
    key, run_logs, monkeypatch
):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.01")
    quotas = QuotaManager()
    subject = QuotaSubject.key(key)
    tracker = UsageTracker(quotas=quotas, quota_subject=subject)
    model = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=1024)

    async def send():
        with using(tracker):
            for tokens in (800, 799, 1, 1):
                async with transmission(model, [], {"max_tokens": tokens}) as (_, response):
                    response.usage = dict(input_tokens=0, output_tokens=tokens)
            with pytest.raises(BudgetExceeded, match="key_daily"):
                async with transmission(model, [], {}):
                    pytest.fail("예약할 수 없는 호출이 전송됐습니다.")

    asyncio.run(send())
    assert [a.status for a in tracker.budget_alerts] == ["warning", "insufficient"]
    (notice,) = [r for r in run_logs() if r["stage"] == "budget"]
    assert notice["status"] == "warning" and notice["error_code"] == "key_daily"
    assert str(key) not in json.dumps(run_logs()) and key.hex not in json.dumps(run_logs())


def test_legacy_key_balance_keeps_confirmed_spend_and_holds(key, budget_path, monkeypatch):
    import sqlite3

    now = budget._now()
    day = now.date()
    bucket = f"key_daily:{day}:{key.hex}"
    with sqlite3.connect(budget_path) as db:
        db.execute("CREATE TABLE spend (bucket TEXT PRIMARY KEY, amount INTEGER, touched INTEGER)")
        db.execute("CREATE TABLE daily_holds (bucket TEXT PRIMARY KEY, amount INTEGER)")
        db.execute("INSERT INTO spend VALUES (?, ?, unixepoch())", (bucket, NANO))
        db.execute("INSERT INTO daily_holds VALUES (?, ?)", (bucket, 200_000_000))
    quotas = QuotaManager()
    subject = QuotaSubject.key(key)
    row = quotas.daily_budgets([subject])[subject]
    assert (row.spent_usd, row.reserved_usd, row.remaining_usd) == (0.8, 0.2, 0)
    with pytest.raises(BudgetExceeded, match="key_daily"):
        asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=1))

    monkeypatch.setattr(budget, "_now", lambda: now + timedelta(hours=73))
    asyncio.run(quotas.reserve(subject, run_id=uuid4(), amount=1))
    with sqlite3.connect(budget_path) as db:
        assert budget._balance(db, bucket) == (NANO, 200_000_000)
        assert not db.execute(
            "SELECT 1 FROM reservation_buckets WHERE bucket=?", (bucket,)
        ).fetchall()
