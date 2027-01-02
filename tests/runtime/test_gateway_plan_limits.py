"""혼합 계획 한도. 합성된 서버 자료와 기존 비용 원장만 사용한다."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Barrier
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core import budget
from app.core.budget import VerifiedCharge, reconcile_charge
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID
from app.core.plan_limits import PlanLedger, RunLimits, Snapshot
from app.core.pricing import PRICES, Price
from app.core.quota import QuotaManager, QuotaSubject

from .test_gateway_plan_routing import NOW, registration, request, scenario


@pytest.fixture
def ledger(budget_path, monkeypatch):
    for name in ("DAILY_USD", "BACKGROUND_USD", "KEY_DAILY_USD", "KEY_DAILY_OVERRIDES"):
        monkeypatch.delenv("HEARTS_LLM_" + name, raising=False)
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.setattr(budget, "_now", lambda: NOW.astimezone(budget.KST))
    monkeypatch.setitem(PRICES, ("openai", LUNA_MODEL_ID), Price(1, 1, 1, None))
    monkeypatch.setitem(PRICES, ("openai", OPENAI_MODEL_ID), Price(2, 2, 2, None))
    return PlanLedger(QuotaManager(plan_path=budget_path), QuotaSubject.key(uuid4()))


def plan(purpose="initial_read", **limits):
    base = RunLimits(
        expires_at=NOW + timedelta(days=5),
        calls=4,
        other_calls=0,
        deep=1,
        other_deep=0,
        tokens=100,
        other_tokens=0,
        cost_nano=100,
        runtime_allowed=True,
    )
    return Snapshot(
        evidence=scenario(purpose),
        limits=base.model_copy(update=limits),
        input_tokens=6,
        output_tokens=4,
    )


def another(data, *, name="next", purpose="initial_read"):
    e = data.evidence
    pos = e.call.position.model_copy(update={"decision_slot": name})
    call = e.call.model_copy(update={"model_call_id": name, "position": pos})
    new = scenario(purpose).model_copy(
        update={
            "call": call,
            "execution": e.execution,
            "current_execution": e.execution,
            "deadline": e.deadline,
            "current_position": pos,
            "registration": registration(purpose),
        }
    )
    return data.model_copy(update={"evidence": new})


def move(ledger, data, step="admit", previous=None, **evidence):
    snapshot = data.model_copy(update={"evidence": data.evidence.model_copy(update=evidence)})
    return ledger.advance(step, request(snapshot.evidence), lambda: snapshot, previous=previous)


def query(ledger, sql):
    with closing(sqlite3.connect(ledger.path)) as db:
        return db.execute(sql).fetchall()


def race(ledger, pair, step="admit", previous=None):
    barrier = Barrier(2)

    def submit(item):
        client = replace(ledger, manager=QuotaManager(plan_path=ledger.path))
        barrier.wait(timeout=5)
        return move(client, item, step, previous)

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(submit, pair))


def test_same_id_same_position_and_recovery(ledger):
    data = plan()
    e = data.evidence
    assert move(ledger, data, "inspect").action == "hold"
    assert move(ledger, data, authorized=None).action == "hold"
    assert move(ledger, data, slot="alternative").action == "deny"
    assert ledger.advance("admit", {**request(e), "cost": 0}, lambda: data).action == "deny"
    assert not query(ledger, "SELECT * FROM plan_calls")
    pair = race(ledger, [data, data])
    assert sorted(r.action for r in pair) == ["existing", "queued"]
    for change, expected in [
        ({"model_call_id": "different"}, "slot_taken"),
        ({"input_version": 8}, "call_conflict"),
    ]:
        assert move(ledger, data, call=e.call.model_copy(update=change)).reason == expected
    assert move(ledger, data, "inspect", authorized=False).action == "deny"
    assert move(ledger, data, "inspect", slot="assigned").action == "deny"
    assigned = data.model_copy(update={"slot_owner": e.call.model_call_id})
    assert move(ledger, assigned, "inspect", slot="assigned").reason == "queued"
    assert move(replace(ledger, subject=None), data, "inspect").action == "deny"
    assert query(ledger, "SELECT count(*) FROM plan_calls") == [(1,)]
    assert not query(ledger, "SELECT * FROM open_reservations")


def test_conditional_and_mandatory_share_a_single_place(ledger):
    data = plan("dependent_plan")
    required = another(data, purpose="required_plan")
    results = race(ledger, [data, required])
    assert sorted(r.action for r in results) == ["deny", "queued"]
    assert {r.reason for r in results} == {"admitted", "escalation"}
    assert query(ledger, "SELECT model, deep FROM plan_calls") == [(OPENAI_MODEL_ID, 1)]
    assert move(ledger, another(data, name="again", purpose="required_plan")).reason == "escalation"
    # 앞선 경합의 승자와 무관하게 다른 실행의 새 판단을 검사한다.
    spent = another(plan(other_deep=1), name="already-deep", purpose="required_plan")
    assert move(ledger, spent).reason == "escalation"


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"other_calls": 4}, "calls"),
        ({"other_tokens": 91}, "tokens"),
        ({"runtime_allowed": False}, "runtime_limit"),
        ({"cost_nano": 9}, "cost"),
        ({"cost_nano": 0}, "cost"),
        ({"expires_at": NOW}, "expired"),
    ],
)
def test_original_usage_is_not_reset(ledger, values, reason):
    data = plan(**values)
    result = move(ledger, data)
    assert (result.action, result.reason) == ("deny", reason)
    # 최초 접수 거래가 취소되면 빈 DB의 테이블 생성도 함께 취소될 수 있다.
    expected = "expired" if reason == "expired" else "inspect_original"
    assert move(ledger, data, "inspect").reason == expected
    assert not query(ledger, "SELECT * FROM plan_calls")
    assert not query(ledger, "SELECT * FROM plan_runs")


def test_raised_limit_does_not_hide_another_call(ledger):
    data = plan(calls=2)
    assert move(ledger, data).action == "queued"
    raised = data.limits.model_copy(update={"calls": 5, "other_calls": 1})
    followup = another(data).model_copy(update={"limits": raised})
    assert move(ledger, followup).reason == "calls"
    assert query(ledger, "SELECT COUNT(*) FROM plan_calls") == [(1,)]


def test_prior_usage_and_one_attempt_across_clients(ledger):
    data = plan(other_calls=3, other_tokens=90, cost_nano=10)
    assert move(ledger, data).action == "queued"
    more = another(data).model_copy(update={"limits": plan().limits})
    assert move(ledger, more).reason == "calls"
    hold = None
    for step, won in [("prepare", "prepared"), ("start", "started"), ("dispatch", "dispatch")]:
        pair = race(ledger, [data, data], step, hold)
        assert sorted(r.action for r in pair) == sorted([won, "hold"])
        winner = next(r for r in pair if r.action == won)
        if hold:
            assert winner.attempt_id == hold.attempt_id
        hold = winner.reservation
        assert query(ledger, "SELECT amount FROM open_reservations") == [(10,)]
    assert not ledger.withdraw(data.evidence.call, attempt_id=hold.attempt_id)
    # 접수 불명은 0원이 아니다. 원 시도에 대한 증빙이 한 번만 반영된다.
    hold.settle(None)
    hold.settle(0)
    assert query(ledger, "SELECT amount,pending FROM open_reservations") == [(10, 1)]
    end = NOW + timedelta(days=1)
    charge = VerifiedCharge(hold.attempt_id, uuid4(), 7, end, end)
    assert reconcile_charge(ledger.path, hold.attempt_id, lambda _: charge)
    assert not reconcile_charge(ledger.path, hold.attempt_id, lambda _: charge)
    assert query(ledger, "SELECT amount FROM spend WHERE bucket LIKE 'run:%'") == [(7,)]
    replay = move(replace(ledger), data)
    assert (replay.action, replay.reason, replay.attempt_id, replay.reservation) == (
        "existing",
        "dispatch",
        hold.attempt_id,
        None,
    )


def test_competing_for_last_funds_and_withdrawal(ledger):
    data = plan(cost_nano=10)
    pair = [data, another(data)]
    for item in pair:
        assert move(ledger, item).action == "queued"
    results = race(ledger, pair, "prepare")
    assert sorted(r.action for r in results) == ["deny", "prepared"]
    winner = next(r for r in results if r.reservation)
    call = pair[results.index(winner)].evidence.call
    assert not ledger.withdraw(call, attempt_id=uuid4())
    assert ledger.withdraw(call, attempt_id=winner.attempt_id)
    assert not ledger.withdraw(call, attempt_id=winner.attempt_id)
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert query(ledger, "SELECT COUNT(*) FROM plan_calls") == [(2,)]
    assert move(ledger, pair[results.index(winner)], "start", winner.reservation).action == "hold"


def test_luna_and_terra_share_run_cost_after_settlement(ledger):
    data = plan(cost_nano=29)
    assert move(ledger, data).action == "queued"
    prepared = move(ledger, data, "prepare").reservation
    started = move(ledger, data, "start", prepared).reservation
    sent = move(ledger, data, "dispatch", started).reservation
    sent.settle(10)
    assert move(ledger, another(data, purpose="required_plan")).reason == "cost"
    assert query(ledger, "SELECT model FROM plan_calls") == [(LUNA_MODEL_ID,)]


@pytest.mark.parametrize("key", ["RUN_USD", "DAILY_USD", "KEY_DAILY_USD"])
def test_limit_lowered_at_dispatch(ledger, monkeypatch, key):
    monkeypatch.setenv("HEARTS_LLM_" + key, "0.000000010")
    data = plan()
    assert move(ledger, data).action == "queued"
    prepared = move(ledger, data, "prepare").reservation
    started = move(ledger, data, "start", prepared).reservation
    monkeypatch.setenv("HEARTS_LLM_" + key, "0.000000009")
    assert move(ledger, data, "dispatch", started).reason == "cost"
    assert ledger.withdraw(data.evidence.call, attempt_id=started.attempt_id)


@pytest.mark.parametrize("removed_before", ["start", "dispatch", None])
def test_keep_run_limit_presence_separate_from_plan_cap(ledger, monkeypatch, removed_before):
    key = "HEARTS_LLM_RUN_USD"
    if removed_before is None:
        monkeypatch.delenv(key)
    data = plan(cost_nano=10)
    assert move(ledger, data).action == "queued"
    hold = move(ledger, data, "prepare").reservation
    for step, expected in [("start", "started"), ("dispatch", "dispatch")]:
        if step == removed_before:
            monkeypatch.delenv(key)
            result = move(ledger, data, step, hold)
            assert (result.action, result.reason) == ("hold", "policy_unavailable")
            assert ledger.withdraw(data.evidence.call, attempt_id=hold.attempt_id)
            assert not query(ledger, "SELECT * FROM open_reservations")
            return
        result = move(ledger, data, step, hold)
        assert result.action == expected
        hold = result.reservation
    hold.settle(10)
    assert move(ledger, another(data)).reason == "cost"


def test_ticket_cancel_deadline_and_inflight_change(ledger, monkeypatch):
    data = plan()
    assert move(ledger, data).action == "queued"
    old = data.evidence.execution
    changed = old.model_copy(update={"generation": old.generation + 1})
    assert move(ledger, data, "prepare", current_execution=changed).reason == "stale_execution"
    assert (
        move(ledger, data, "prepare", execution=changed, current_execution=changed).reason
        == "call_conflict"
    )
    cancelled = data.model_copy(
        update={"evidence": data.evidence.model_copy(update={"need": "cancelled"})}
    )
    reads = iter([data, cancelled])
    assert (
        ledger.advance("prepare", request(data.evidence), lambda: next(reads)).reason
        == "evidence_changed"
    )
    assert not query(ledger, "SELECT * FROM open_reservations")
    prepared = move(ledger, data, "prepare").reservation
    assert move(ledger, data, "start", prepared, authorized=False).action == "deny"
    monkeypatch.setattr(budget, "_now", lambda: data.evidence.deadline)
    assert move(ledger, data, "start", prepared).reason == "expired"
    assert ledger.withdraw(data.evidence.call, attempt_id=prepared.attempt_id)


def test_rollover_reprices_same_attempt_and_blocks_next_day(ledger, monkeypatch):
    data = plan()
    data = data.model_copy(
        update={"evidence": data.evidence.model_copy(update={"deadline": data.limits.expires_at})}
    )
    assert move(ledger, data).action == "queued"
    prepared = move(ledger, data, "prepare").reservation
    monkeypatch.setattr(budget, "_now", lambda: NOW.astimezone(budget.KST) + timedelta(days=1))
    monkeypatch.setitem(PRICES, ("openai", LUNA_MODEL_ID), Price(2, 2, 2, None))
    started = move(ledger, data, "start", prepared).reservation
    assert started.attempt_id == prepared.attempt_id
    assert (started.day, started.amount) == (prepared.day + timedelta(days=1), 20)
    monkeypatch.setattr(budget, "_now", lambda: NOW.astimezone(budget.KST) + timedelta(days=2))
    assert move(ledger, data, "dispatch", started).reason == "period_changed"
    assert ledger.withdraw(data.evidence.call, attempt_id=started.attempt_id)


def test_consumed_proposal_requires_same_owner_and_remaining_authority(ledger):
    data = plan("dependent_plan")
    assert move(ledger, data).action == "queued"
    call = data.evidence.call.model_call_id
    current = data.model_copy(
        update={
            "slot_owner": call,
            "review_owner": call,
            "deep_owner": call,
            "evidence": data.evidence.model_copy(
                update={
                    "slot": "assigned",
                    "review_state": "consumed",
                    "escalation_available": False,
                }
            ),
        }
    )
    assert move(ledger, current, "inspect").reason == "queued"
    for field in ("review_owner", "deep_owner", "slot_owner"):
        other = current.model_copy(update={field: "someone-else"})
        assert move(ledger, other, "prepare").action == "deny"
    lowered = current.model_copy(update={"limits": current.limits.model_copy(update={"deep": 0})})
    assert move(ledger, lowered, "prepare").reason == "escalation"
    assert move(ledger, current, "prepare", authorized=False).reason == "authorization"
    prepared = move(ledger, current, "prepare").reservation
    assert prepared and move(ledger, current, "start", prepared).action == "started"
    assert query(ledger, "SELECT count(*),sum(deep) FROM plan_calls") == [(1, 1)]


def test_price_table_must_still_match_at_dispatch(ledger, monkeypatch):
    data = plan()
    assert move(ledger, data).action == "queued"
    ready = move(ledger, data, "prepare").reservation
    started = move(ledger, data, "start", ready).reservation
    key = ("openai", LUNA_MODEL_ID)
    original = PRICES[key]
    monkeypatch.setitem(PRICES, key, Price(1, 1, 0, None))
    assert move(ledger, data, "dispatch", started).reason == "price_changed"
    monkeypatch.setitem(PRICES, key, original)

    def raised():
        monkeypatch.setitem(PRICES, key, Price(2, 2, 2, None))
        return data

    reads = iter([lambda: data, raised])
    result = ledger.advance(
        "dispatch", request(data.evidence), lambda: next(reads)(), previous=started
    )
    assert result.reason == "price_changed"
    assert ledger.withdraw(data.evidence.call, attempt_id=started.attempt_id)


def test_key_budget_owner_is_pinned(ledger, monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_KEY_DAILY_USD", "1")
    owner = uuid4()
    ledger = replace(ledger, manager=QuotaManager(plan_path=ledger.path, person_of=lambda _: owner))
    data = plan().model_copy(update={"key_owner": owner})
    assert move(ledger, data).action == "queued"
    owner = uuid4()
    assert move(ledger, data, "prepare").reason == "owner_changed"
    assert (
        move(ledger, data.model_copy(update={"key_owner": owner}), "prepare").reason
        == "call_conflict"
    )
    assert not query(ledger, "SELECT * FROM open_reservations")


def test_repeated_local_deadline_change_rolls_back(ledger, monkeypatch):
    zone = ZoneInfo("America/New_York")
    end = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
    monkeypatch.setattr(
        budget, "_now", lambda: end.replace(minute=10, fold=1).astimezone(budget.KST)
    )
    data = plan(expires_at=end)
    current = data.model_copy(
        update={"evidence": data.evidence.model_copy(update={"deadline": end})}
    )
    assert move(ledger, current).action == "queued"
    changed = current.model_copy(
        update={"evidence": current.evidence.model_copy(update={"deadline": end.replace(fold=0)})}
    )
    reads = iter([current, changed])
    result = ledger.advance("prepare", request(current.evidence), lambda: next(reads))
    assert result.reason == "evidence_changed"
    assert not query(ledger, "SELECT * FROM open_reservations")


def test_lost_start_response_can_only_be_closed(ledger):
    data = plan()
    assert move(ledger, data).action == "queued"
    ready = move(ledger, data, "prepare").reservation
    assert move(ledger, data, "start", ready).action == "started"
    recovered = replace(ledger, manager=QuotaManager(plan_path=ledger.path))
    info = move(recovered, data, "inspect")
    assert info.reservation is None and info.reason == "started"
    assert not replace(recovered, subject=None).withdraw(
        data.evidence.call, attempt_id=info.attempt_id
    )
    assert recovered.withdraw(data.evidence.call, attempt_id=info.attempt_id)
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert move(ledger, data, "start", ready).action == "hold"
    assert move(ledger, data).reason == "closed"


def test_long_lived_run_spend_survives_normal_cleanup(ledger, monkeypatch):
    data = plan(cost_nano=29)
    assert move(ledger, data).action == "queued"
    ready = move(ledger, data, "prepare").reservation
    started = move(ledger, data, "start", ready).reservation
    move(ledger, data, "dispatch", started).reservation.settle(10)
    later = NOW.astimezone(budget.KST) + timedelta(days=4)
    monkeypatch.setattr(budget, "_now", lambda: later)
    budget.Reservation.reserve(
        ledger.path, uuid4(), 1, run_limit=10, background=False, daily=[]
    ).settle(0)
    followup = another(data, purpose="required_plan")
    assert move(ledger, followup, deadline=later + timedelta(minutes=1)).reason == "cost"
    monkeypatch.setattr(budget, "_now", lambda: later + timedelta(days=5))
    assert move(ledger, data, "inspect").reason == "expired"
    assert not query(ledger, "SELECT * FROM plan_calls")


def test_lost_prepare_can_be_closed_after_expiry_without_reissuing(ledger, monkeypatch):
    data = plan()
    call = data.evidence.call
    assert move(ledger, data).action == "queued"
    assert move(ledger, data, "prepare").action == "prepared"
    monkeypatch.setattr(budget, "_now", lambda: data.evidence.deadline)
    assert move(ledger, data, "inspect").reason == "expired"
    assert not ledger.withdraw(call.model_copy(update={"input_version": 99}))
    assert ledger.withdraw(call)
    assert not ledger.withdraw(call)
    assert not query(ledger, "SELECT * FROM open_reservations")
    assert query(ledger, "SELECT state FROM plan_calls") == [("closed",)]


def test_other_calls_use_same_run_ledger_even_without_optional_limits(ledger, monkeypatch):
    monkeypatch.delenv("HEARTS_LLM_RUN_USD")
    data = plan(cost_nano=15)
    run = data.evidence.call.position.run_id

    def normal(run_id, amount):
        return asyncio.run(ledger.manager.reserve(ledger.subject, run_id=run_id, amount=amount))

    normal(run, 5).settle(5)
    assert move(ledger, data).action == "queued"
    assert move(ledger, data, "prepare").action == "prepared"
    with pytest.raises(budget.BudgetExceeded, match="run"):
        normal(run, 1)
    with pytest.raises(budget.BudgetExceeded, match="run"):
        budget.Reservation.reserve(ledger.path, run, 1, run_limit=100, background=False, daily=[])
    assert normal(uuid4(), 1).amount == 1
    assert move(replace(ledger, manager=QuotaManager()), data, "inspect").action == "hold"
    assert query(ledger, "SELECT amount FROM spend WHERE bucket LIKE 'run:%' ORDER BY amount") == [
        (1,),
        (15,),
    ]
