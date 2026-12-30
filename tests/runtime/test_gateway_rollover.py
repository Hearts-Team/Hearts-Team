"""모델 예약과 실제 전송 사이에 한국 날짜·단가·한도가 바뀌는 경우."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core import budget, key_usage, usage
from app.core.bedrock_limiter import EvidenceChanged, WaitBudget, wait_scope
from app.core.budget import NANO, BudgetExceeded
from app.core.config import OPENAI_MODEL_ID
from app.core.key_usage import UsageLedger
from app.core.pricing import PRICES, Price
from app.core.quota import QuotaManager, QuotaSubject
from app.core.usage import UsageTracker, transmission, using

MODEL = SimpleNamespace(region_name="openai", model_id=OPENAI_MODEL_ID, max_tokens=10)
ROUTE = MODEL.region_name, MODEL.model_id
OLD, NEW = Price(1, 1, 1, None), Price(2, 2, 2, None)
INITIAL = budget.estimate([], {}, MODEL.max_tokens, OLD)
REVISED = budget.estimate([], {}, MODEL.max_tokens, NEW)
BEFORE = datetime(2030, 4, 1, 23, 59, 59, tzinfo=budget.KST)
AFTER = BEFORE + timedelta(seconds=1)


@pytest.fixture
def clock(monkeypatch):
    for name in ("RUN_USD", "DAILY_USD", "BACKGROUND_USD", "KEY_DAILY_USD", "KEY_DAILY_OVERRIDES"):
        monkeypatch.delenv("HEARTS_LLM_" + name, raising=False)
    moment = SimpleNamespace(now=BEFORE)
    monkeypatch.setattr(budget, "_now", lambda: moment.now)
    monkeypatch.setattr(usage, "today", lambda: moment.now.date())
    monkeypatch.setattr(key_usage, "today", lambda: moment.now.date())
    monkeypatch.setitem(PRICES, ROUTE, OLD)
    return moment


@pytest.mark.parametrize(
    ("remaining", "denied"),
    [(REVISED, None), (REVISED - 1, "insufficient"), (0, "exhausted")],
    ids=["exact", "short", "exhausted"],
)
def test_midnight_reprices_original_reservation(budget_path, monkeypatch, clock, remaining, denied):
    key = uuid4()
    subject = QuotaSubject.key(key)
    limit = REVISED + 7
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", f"0.{limit:09d}")
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", f"0.{REVISED + 5:09d}")
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "2")
    monkeypatch.setenv("HEARTS_LLM_BACKGROUND_USD", "1")
    attempts = []

    class Midnight(QuotaManager):
        async def reserve(self, *args, **kwargs):
            hold = await super().reserve(*args, **kwargs)
            assert hold.day == BEFORE.date() and hold.amount == INITIAL
            attempts.append(hold.attempt_id.hex)
            clock.now = AFTER
            monkeypatch.setitem(PRICES, ROUTE, NEW)
            return hold

    tracker = UsageTracker(quotas=Midnight(), quota_subject=subject, background=True)

    async def send():
        # 전날 같은 실행에서 5를 썼고, 새 날짜에는 다른 실행이 먼저 일부를 썼다.
        for when, run, amount in (
            (AFTER, uuid4(), limit - remaining),
            (BEFORE, tracker.run_id, 5),
        ):
            clock.now = when
            prior = await QuotaManager().reserve(
                subject, run_id=run, amount=min(amount, REVISED), background=True
            )
            # 실제 청구가 최초 상한보다 커도 전액을 선사용분에 넣는다.
            prior.settle(amount)
        with using(tracker):
            async with transmission(MODEL, [], {}) as (_, response):
                assert not denied
                with closing(sqlite3.connect(budget_path)) as db:
                    rows = db.execute("SELECT attempt, day, amount FROM open_reservations")
                    assert rows.fetchall() == [(attempts[0], AFTER.date().isoformat(), REVISED)]
                # 응답 전에 단가와 날짜가 다시 바뀌어도 송신일과 당시 단가를 쓴다.
                clock.now += timedelta(days=1)
                monkeypatch.setitem(PRICES, ROUTE, OLD)
                response.usage = dict(input_tokens=1, output_tokens=1)

    with closing(UsageLedger()) as meter:
        tracker.meter = meter, key
        if denied:
            with pytest.raises(BudgetExceeded, match="^key_daily$") as error:
                asyncio.run(send())
            assert error.value.alert.status == denied
            assert tracker.summary() is None
        else:
            asyncio.run(send())
            assert tracker.summary().estimated_cost_usd == 4 / NANO
        assert meter.report(1, key)[0].total.requests == 0
        sent = meter.report(2, key)[0].total
        assert sent.requests == int(not denied)
        assert sent.known_cost_usd == (0 if denied else 4) / NANO

    assert len(attempts) == 1
    actual = 0 if denied else 4
    with closing(sqlite3.connect(budget_path)) as db:
        spend = dict(db.execute("SELECT bucket, amount FROM spend"))
        assert spend[f"run:{tracker.run_id}"] == 5 + actual
        for day, total in ((BEFORE.date(), 5), (AFTER.date(), limit - remaining + actual)):
            assert spend[f"daily:{day}"] == spend[f"background:{day}"] == total
            assert spend[f"key_daily:{day}:{key.hex}"] == total
        assert not db.execute("SELECT 1 FROM daily_holds WHERE amount != 0").fetchall()
        assert not db.execute("SELECT 1 FROM open_reservations").fetchall()


def test_midnight_only_one_sender_can_take_last_balance(budget_path, monkeypatch, clock):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", f"0.{2 * INITIAL:09d}")
    ready = asyncio.Barrier(2)

    class Midnight(QuotaManager):
        async def reserve(self, *args, **kwargs):
            hold = await super().reserve(*args, **kwargs)
            assert hold.day == BEFORE.date()
            await ready.wait()
            clock.now = AFTER
            return hold

    async def send():
        with using(UsageTracker(quotas=Midnight())):
            async with transmission(MODEL, [], {}):
                return "sent"  # 사용량을 모르는 첫 요청은 계속 잔액을 점유한다.

    async def compete():
        clock.now = AFTER
        prior = await QuotaManager().reserve(None, run_id=uuid4(), amount=INITIAL)
        prior.settle(INITIAL)
        clock.now = BEFORE
        async with asyncio.timeout(5):
            return await asyncio.gather(send(), send(), return_exceptions=True)

    results = asyncio.run(compete())
    assert results.count("sent") == 1
    assert [str(r) for r in results if isinstance(r, BudgetExceeded)] == ["daily"]
    with closing(sqlite3.connect(budget_path)) as db:
        spend = dict(db.execute("SELECT bucket, amount FROM spend"))
        assert spend.get(f"daily:{BEFORE.date()}", 0) == 0
        assert spend[f"daily:{AFTER.date()}"] == 2 * INITIAL
        assert db.execute("SELECT day, amount, pending FROM open_reservations").fetchall() == [
            (AFTER.date().isoformat(), INITIAL, 1)
        ]


@pytest.mark.parametrize(
    "change",
    [
        "run",
        "daily",
        "key_daily",
        "background",
        "plan",
        "plan_error",
        "enable",
        "remove",
        "path",
        "raise",
        "no_price",
        "no_output",
        "invalid",
    ],
)
def test_same_day_policy_change_blocks_send(budget_path, monkeypatch, clock, change):
    plans = Mock()
    plans.daily_limit_nano.return_value = INITIAL
    subject = QuotaSubject.user(uuid4()) if change.startswith("plan") else QuotaSubject.key(uuid4())
    scope = change if change in ("daily", "key_daily", "background") else "run"
    setting = f"HEARTS_LLM_{scope.upper()}_USD"
    if change != "enable":
        monkeypatch.setenv(setting, f"0.{INITIAL:09d}")
    prepared = []

    class Changed(QuotaManager):
        async def reserve(self, *args, **kwargs):
            hold = await super().reserve(*args, **kwargs)
            assert (hold is None) == (change == "enable")
            prepared.append(hold)
            if change == "plan":
                plans.daily_limit_nano.return_value = 0
            elif change == "plan_error":
                plans.daily_limit_nano.side_effect = RuntimeError("offline")
            elif change == "remove":
                monkeypatch.delenv(setting)
            elif change == "path":
                monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(budget_path.with_suffix(".other")))
            elif change == "no_price":
                monkeypatch.delitem(PRICES, ROUTE)
            elif change == "no_output":
                monkeypatch.setattr(MODEL, "max_tokens", None)
            elif change == "invalid":
                monkeypatch.setenv(setting, "unknown")
            elif change == "raise":
                # 새 단가가 원 실행 상한을 넘으면 설정 증액만으로 허용하지 않는다.
                monkeypatch.setenv(setting, f"0.{REVISED:09d}")
                monkeypatch.setitem(PRICES, ROUTE, NEW)
            else:
                monkeypatch.setenv(setting, "0")
            return hold

    tracker = UsageTracker(
        quotas=Changed(plans=plans), quota_subject=subject, background=change == "background"
    )

    async def send():
        with using(tracker):
            async with transmission(MODEL, [], {}):
                pytest.fail("변경된 한도 확인 전에 전송했습니다.")

    with pytest.raises(BudgetExceeded):
        asyncio.run(send())
    assert len(prepared) == 1
    assert tracker.summary() is None
    if change != "enable":
        with closing(sqlite3.connect(budget_path)) as db:
            assert not db.execute("SELECT 1 FROM spend WHERE amount != 0").fetchall()
            assert not db.execute("SELECT 1 FROM open_reservations").fetchall()


def test_start_once_even_when_amount_and_day_are_unchanged(budget_path, monkeypatch, clock):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    run = uuid4()

    async def compete():
        prepared = await QuotaManager().reserve(None, run_id=run, amount=INITIAL)

        async def start():
            return await QuotaManager().start(
                prepared, None, run_id=run, amount=lambda: INITIAL, background=False
            )

        results = await asyncio.gather(start(), start(), return_exceptions=True)
        assert [str(r) for r in results if isinstance(r, BudgetExceeded)] == [
            "reservation_mismatch"
        ]
        ((winner, _),) = [r for r in results if isinstance(r, tuple)]
        assert winner.attempt_id == prepared.attempt_id
        prepared.settle(0)
        prepared.settle(5)
        with pytest.raises(BudgetExceeded, match="reservation_mismatch"):
            await start()
        with closing(sqlite3.connect(budget_path)) as db:
            assert db.execute("SELECT attempt FROM reservation_starts").fetchall() == [
                (winner.attempt_id.hex,)
            ]
            assert dict(db.execute("SELECT bucket, amount FROM spend"))[f"run:{run}"] == INITIAL
        winner.settle(4)

    asyncio.run(compete())
    with closing(sqlite3.connect(budget_path)) as db:
        assert not db.execute("SELECT 1 FROM reservation_starts").fetchall()
        assert dict(db.execute("SELECT bucket, amount FROM spend"))[f"run:{run}"] == 4


def test_migration_write_failure_preserves_original_hold(budget_path, monkeypatch, clock):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    run = uuid4()

    async def migrate():
        manager = QuotaManager()
        prepared = await manager.reserve(None, run_id=run, amount=INITIAL)
        with closing(sqlite3.connect(budget_path)) as db:
            db.execute(
                "CREATE TRIGGER fail BEFORE INSERT ON reservation_starts "
                "BEGIN SELECT RAISE(ABORT, 'offline'); END"
            )
        clock.now = AFTER
        with pytest.raises(BudgetExceeded, match="ledger_unavailable"):
            await manager.start(
                prepared, None, run_id=run, amount=lambda: REVISED, background=False
            )
        return prepared

    original = asyncio.run(migrate())
    with closing(sqlite3.connect(budget_path)) as db:
        assert db.execute("SELECT attempt, day, amount FROM open_reservations").fetchall() == [
            (original.attempt_id.hex, BEFORE.date().isoformat(), INITIAL)
        ]
        assert dict(db.execute("SELECT bucket, amount FROM spend")) == dict.fromkeys(
            original.buckets, INITIAL
        )
        assert db.execute("SELECT bucket, amount FROM daily_holds").fetchall() == [
            (f"daily:{BEFORE.date()}", INITIAL)
        ]
    original.settle(0)


@pytest.mark.parametrize("spare", [0, -1])
def test_positive_key_override_includes_other_holds(budget_path, monkeypatch, clock, spare):
    from app.core.key_usage import usage_id

    key = uuid4()
    subject = QuotaSubject.key(usage_id(key))
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")

    class Lower(QuotaManager):
        async def reserve(self, *args, **kwargs):
            hold = await super().reserve(*args, **kwargs)
            limit = INITIAL + 3 + spare
            monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_OVERRIDES", f'{{"{key}": "0.{limit:09d}"}}')
            return hold

    async def run():
        other = await QuotaManager().reserve(subject, run_id=uuid4(), amount=3)
        with using(UsageTracker(quotas=Lower(), quota_subject=subject)):
            try:
                async with transmission(MODEL, [], {}) as (_, response):
                    assert spare == 0
                    response.usage = dict(input_tokens=1, output_tokens=1)
            except BudgetExceeded as e:
                assert spare == -1 and str(e) == "key_daily"
            with closing(sqlite3.connect(budget_path)) as db:
                assert db.execute("SELECT attempt, amount FROM open_reservations").fetchall() == [
                    (other.attempt_id.hex, 3)
                ]
                assert dict(db.execute("SELECT bucket, amount FROM spend"))[
                    f"daily:{BEFORE.date()}"
                ] == (3 if spare else 5)

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["evidence", "cancel"])
def test_interrupted_start_cannot_leak_or_send_moved_hold(budget_path, monkeypatch, clock, stop):
    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    active = True
    resume = Event()
    subject = QuotaSubject.user(uuid4())

    async def verify():
        if not active:
            raise EvidenceChanged

    async def scenario():
        nonlocal active
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        class Plans:
            def daily_limit_nano(self, user):
                if clock.now == AFTER:
                    loop.call_soon_threadsafe(entered.set)
                    assert resume.wait(3)
                return INITIAL

        class Midnight(QuotaManager):
            async def reserve(self, *args, **kwargs):
                hold = await super().reserve(*args, **kwargs)
                clock.now = AFTER
                return hold

        tracker = UsageTracker(quotas=Midnight(plans=Plans()), quota_subject=subject)

        async def run():
            with using(tracker), wait_scope(WaitBudget(verify_send=verify)):
                async with transmission(MODEL, [], {}):
                    pytest.fail("중단된 시도 송신")

        pending = asyncio.create_task(run())
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if stop == "cancel":
                pending.cancel()
                await asyncio.sleep(0)
                pending.cancel()
            else:
                active = False
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError if stop == "cancel" else EvidenceChanged):
            await pending
        assert tracker.summary() is None

    asyncio.run(scenario())
    with closing(sqlite3.connect(budget_path)) as db:
        assert not db.execute("SELECT 1 FROM open_reservations").fetchall()
        assert not db.execute("SELECT 1 FROM spend WHERE amount<>0").fetchall()
        assert not db.execute("SELECT 1 FROM daily_holds WHERE amount<>0").fetchall()


@pytest.mark.parametrize(("cost", "status"), [(1, "warning"), (INITIAL, "exhausted")])
def test_sdk_limit_decrease_warns_once_at_threshold(
    budget_path, monkeypatch, clock, run_logs, cost, status
):
    from app.core.send_guard import check_openai_send

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", "1")
    tracker = UsageTracker()
    limit = 5 * INITIAL
    spent = (4 * INITIAL - 1) if status == "warning" else (limit - INITIAL)

    async def send():
        prior = await tracker.quotas.reserve(None, run_id=uuid4(), amount=spent)
        prior.settle(spent)
        with using(tracker):
            async with transmission(MODEL, [], {}) as (wait, response):
                # 다른 보류를 제외한 확정액이 새 한도의 80% 또는 100%에 정확히 도달한다.
                monkeypatch.setenv("HEARTS_LLM_DAILY_USD", f"0.{limit:09d}")
                await wait(check_openai_send(None))
                response.usage = dict(input_tokens=cost, output_tokens=0)

    asyncio.run(send())
    assert tracker.summary().total_requests == 1
    assert [(a.scope, a.status) for a in tracker.budget_alerts] == [("server", status)]
    (notice,) = [row for row in run_logs() if row["stage"] == "budget"]
    assert (notice["error_code"], notice["status"]) == ("daily", status)


def test_sdk_midnight_does_not_report_yesterdays_shortfall(budget_path, monkeypatch, clock):
    from app.core.send_guard import check_openai_send

    monkeypatch.setenv("HEARTS_LLM_DAILY_USD", f"0.{INITIAL + 1:09d}")
    tracker = UsageTracker()

    async def send():
        other = await tracker.quotas.reserve(None, run_id=uuid4(), amount=1)
        with using(tracker):
            async with transmission(MODEL, [], {}) as (wait, _):
                # 다른 요청이 예상보다 1 더 써서 전날 잔액만 부족해졌다.
                other.settle(2)
                clock.now = AFTER
                await wait(check_openai_send(None))
                pytest.fail("자정 전에 확정한 시도를 다음 날 전송했습니다.")

    with pytest.raises(BudgetExceeded):
        asyncio.run(send())
    assert clock.now == AFTER
    assert tracker.summary() is None
    assert tracker.budget_alerts == ()
    with closing(sqlite3.connect(budget_path)) as db:
        spend = dict(db.execute("SELECT bucket, amount FROM spend"))
        assert spend[f"daily:{BEFORE.date()}"] == 2
        assert spend.get(f"daily:{AFTER.date()}", 0) == 0
        assert not db.execute("SELECT 1 FROM open_reservations").fetchone()
