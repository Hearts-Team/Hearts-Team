"""일별 LLM 비용 예약과 정산. 외부 모델이나 사용자 데이터가 필요 없다."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from app.core import budget
from app.core.budget import BudgetExceeded, Limits, Reservation, daily_budgets
from app.core.config import OPENAI_MODEL_ID
from app.core.key_usage import NANO, usage_id
from app.core.usage import UsageTracker, transmission, using


@pytest.fixture
def key(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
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
            Limits.load()
        assert str(key) not in str(error.value)
    monkeypatch.setenv(name, json.dumps({str(key): 0}))
    limits = Limits.load()
    assert limits.for_key(usage_id(key)) == 0
    assert limits.for_key(None) is None
    assert limits.for_key(uuid4()) == NANO
    with pytest.raises(BudgetExceeded, match="key_daily") as error:
        Reservation.reserve(limits, uuid4(), False, 1, usage_id(key))
    assert error.value.alert.status == "exhausted"


def test_simultaneous_key_reservations_roll_back_server_debit_and_warn_once(key):
    limits = Limits.load()

    async def compete():
        return await asyncio.gather(
            *(budget.reserve(limits, uuid4(), False, 600_000_000, key) for _ in range(2)),
            return_exceptions=True,
        )

    results = asyncio.run(compete())
    (first,) = [item for item in results if isinstance(item, Reservation)]
    (denied,) = [item for item in results if isinstance(item, BudgetExceeded)]
    assert denied.alert.scope == "key" and denied.alert.status == "insufficient"
    second = Reservation.reserve(limits, uuid4(), False, 400_000_000, key)
    # 두 예약이 100%를 차지해도 아직 사용한 금액은 없다.
    for row in daily_budgets([key, None]).values():
        assert row.reserved_usd == 1 and row.spent_usd == 0 and row.status == "ok"
    assert not first.settle(550_000_000)
    (alert,) = second.settle(250_000_000)
    assert alert.scope == "key" and alert.status == "warning"
    assert not Reservation.reserve(limits, uuid4(), False, 1, key).settle(1)
    assert daily_budgets([key])[key].remaining_usd == 0.199999999


def test_midnight_settlement_and_restored_warnings(key, monkeypatch):
    now = datetime(2030, 1, 1, 23, 59, tzinfo=budget.KST)
    monkeypatch.setattr(budget, "_now", lambda: now)
    monkeypatch.setattr("app.core.usage.today", lambda: now.date())
    tracker = UsageTracker()
    first = Reservation.reserve(Limits.load(), uuid4(), False, NANO, key)
    (warning,) = first.settle(800_000_000)
    tracker.add_alert(warning, first.day)
    saved = tracker.snapshot()
    assert UsageTracker(saved).budget_alerts == (warning,)
    last = Reservation.reserve(Limits.load(), uuid4(), False, 200_000_000, key)
    now += timedelta(minutes=1)
    (old,) = last.settle(200_000_000)
    tracker.add_alert(old, last.day)
    assert tracker.budget_alerts == UsageTracker(saved).budget_alerts == ()
    assert daily_budgets([key])[key].remaining_usd == 1
    assert daily_budgets([None])[None].remaining_usd == 2


def test_rejected_unknown_and_unkeyed_sends(key, monkeypatch):
    monkeypatch.delenv("HEARTS_LLM_DAILY_USD")
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.01")
    tracker = UsageTracker()
    tracker.usage_key_id = key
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
            assert daily_budgets([key])[key].reserved_usd == 0
            async with transmission(model, [], {}):
                pass  # 사용량 미확인
            with pytest.raises(BudgetExceeded, match="key_daily"):
                async with transmission(model, [], {}):
                    pytest.fail("잔액을 초과한 요청을 전송했습니다.")

    asyncio.run(send())
    assert tracker.budget_alerts[0].status == "insufficient"
    row = daily_budgets([key])[key]
    assert row.spent_usd == 0 and row.reserved_usd > 0.005
    assert row.status == "ok"


def test_threshold_is_logged_once_and_visible_after_insufficient_balance(
    key, run_logs, monkeypatch
):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "0.01")
    tracker = UsageTracker()
    tracker.usage_key_id = key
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
