"""가상 일정의 실행권 보존과 선제 업무에서의 선택적 취향 조회."""

import asyncio
import json
from asyncio import run
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import (
    Action,
    BookingDecision,
    Memory,
    PreferenceAnswer,
    Scope,
    Task,
    Verification,
)
from app.contracts.booking import AccountChoice, BookingReadError, CalendarDispatch, TargetCandidate
from app.contracts.interfaces import ActionConflict, DispatchGate, ExecutionClaim, PreferenceStore
from app.memory import retrieval
from mocks.integration import FakeBookingResources
from mocks.memory import FakeOperationStore, FakePreferenceStore

EXAMPLES = Path(__file__).parents[1] / "examples" / "notifications"
NOW = datetime.fromisoformat("2030-04-08T10:30:00+09:00")
SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4())


@pytest.fixture
def calendar_change():
    raw = json.loads((EXAMPLES / "booking/dental-evidence.json").read_text())
    account = AccountChoice.model_validate(raw["account"])
    target = TargetCandidate.model_validate(raw["candidate"])
    calendar = FakeBookingResources(
        SCOPE,
        accounts=[account],
        targets={"notice": (target,)},
        now=lambda: NOW,
        valid_until=NOW + timedelta(minutes=10),
    )
    action = Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=SCOPE.model_copy(update={"account_id": account.account_id}),
        tool_name="update_calendar_event",
        expected_revision=target.event.revision,
        arguments={
            "event_id": target.event.event_id,
            "changes": {key: raw["report"][key] for key in ("start", "end")},
        },
    )
    return action, calendar, target.refs.target_ref


@pytest.mark.parametrize("verdict", ["unknown", "not_applied"])
def test_older_or_conflicting_observations_cannot_replace_the_latest(calendar_change, verdict):
    action, _, _ = calendar_change
    store = FakeOperationStore()
    owner = run(store.try_claim(action))
    latest = Verification(
        operation_id=action.operation_id,
        verdict=verdict,
        checked_at=NOW + timedelta(seconds=2),
        evidence={"revision": 1},
    )
    run(store.record_verification(action, latest))
    run(store.record_verification(action, latest))
    for changes in (
        {"checked_at": NOW, "verdict": "not_applied"},
        {"verdict": "applied"},
        {"evidence": {"revision": True}},
    ):
        with pytest.raises(ActionConflict):
            run(store.record_verification(action, latest.model_copy(update=changes)))
        assert run(store.lookup(action)) == latest
    # 미확정 제출은 관찰보다 늦어도 최초 선점자의 제출 횟수만 소비한다.
    dispatch = CalendarDispatch(
        dispatch="unknown", result={"operation_id": action.operation_id, "outcome": "unknown"}
    )
    run(store.record_result(owner, dispatch.for_record(action)))
    assert run(store.lookup(action)) == latest
    run(store.record_verification(action, latest))
    with pytest.raises(ActionConflict):
        run(store.record_verification(action, latest.model_copy(update={"checked_at": NOW})))
    newer = latest.model_copy(update={"checked_at": NOW + timedelta(seconds=3)})
    run(store.record_verification(action, newer))
    with pytest.raises(ActionConflict):
        run(store.record_result(owner, dispatch.for_record(action)))
    assert run(store.lookup(action)) == newer


def test_unknown_claim_is_read_only_and_retention_starts_at_first_claim(calendar_change):
    action, calendar, _ = calendar_change
    now = NOW
    store = FakeOperationStore(now=lambda: now, retention=timedelta(minutes=5))
    store.lose_next_claim_reply = True
    original = action.model_dump_json()
    with pytest.raises(TimeoutError):
        run(store.try_claim(action))
    restored = Action.model_validate_json(original)
    now += timedelta(minutes=4)
    assert run(store.lookup(restored)) == "in_progress"
    # 다른 요청도 실행권을 받지 못하며 최초 기한이 연장되지 않는다.
    assert run(store.try_claim(restored)) == "in_progress"
    now = NOW + store.retention
    for read in (store.lookup, store.try_claim):
        with pytest.raises(BookingReadError, match="incomplete"):
            run(read(restored))
    assert calendar.update_calls == 0


def test_owner_records_only_the_failure_after_a_late_stop(calendar_change):
    async def scenario():
        action, calendar, target = calendar_change
        store = FakeOperationStore()
        owner = await store.try_claim(action)
        waiting, stopped = asyncio.Event(), asyncio.Event()

        async def pause():
            waiting.set()
            await stopped.wait()

        calendar.before_send = pause
        gate = DispatchGate(send_before=NOW + timedelta(minutes=5), stopped=stopped.is_set)
        sending = asyncio.create_task(
            calendar.update_guarded(action, expected_target_ref=target, gate=gate)
        )
        await asyncio.wait_for(waiting.wait(), timeout=1)
        observed = Verification(operation_id=action.operation_id, verdict="unknown", checked_at=NOW)
        await store.record_verification(action, observed)
        stopped.set()
        dispatch = await sending
        assert (dispatch.dispatch, dispatch.reason, calendar.update_calls) == (
            "not_sent",
            "stopped",
            0,
        )
        result = dispatch.for_record(action)
        other = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        with pytest.raises(ActionConflict):
            await store.record_result(other, result)
        await store.record_result(owner, result)
        with pytest.raises(ActionConflict):
            await store.record_result(owner, result)
        saved = await store.lookup(Action.model_validate_json(action.model_dump_json()))
        assert saved.model_dump(exclude_defaults=True) == {
            "operation_id": action.operation_id,
            "outcome": "failed",
        }

    run(scenario())


@pytest.mark.parametrize(
    "option, meaning",
    [("morning", "검진은 오전을 선호함"), ("morning_only", "검진은 오전만 가능하다고 답함")],
)
def test_preference_is_a_scoped_memory_not_an_approval(monkeypatch, option, meaning):
    raw = json.loads((EXAMPLES / "checkup.json").read_text())
    answer = PreferenceAnswer.model_validate(raw["preference"] | {"option_id": option})
    issued = {"morning": "검진은 오전을 선호함", "morning_only": "검진은 오전만 가능하다고 답함"}
    fake = FakePreferenceStore(SCOPE, questions={answer.question_id: issued})
    store: PreferenceStore = fake
    with pytest.raises(ValueError):
        run(store.record_preference(SCOPE.model_copy(update={"user_id": uuid4()}), answer))
    with pytest.raises(ValueError):
        run(store.record_preference(SCOPE, answer.model_copy(update={"option_id": "approve"})))
    assert not fake.records
    run(store.record_preference(SCOPE, answer))
    task = Task(
        task_id=uuid4(), scope=SCOPE, source="proactive", goal="검진 예약", constraints=["올해"]
    )
    select = AsyncMock(return_value=retrieval.Selection(ids=[]))
    monkeypatch.setattr(retrieval.gateway, "structured", select)

    def context_for(current):
        return run(retrieval.build_context(current, list(fake.records.values()), model=None))

    context = context_for(task)
    (memory,) = context.memories
    assert context.scope == SCOPE and memory.about_user
    assert memory.source == "balance_game_preference" and memory.text == meaning
    assert task.constraints == ["올해"]
    with pytest.raises(ValidationError):
        BookingDecision.model_validate(memory.model_dump())
    # 본인의 취향은 모델이 고르지 않아도 넘어간다. 무엇에 관한 취향인지는 글에 남아 있다.
    assert context_for(task.model_copy(update={"goal": "치과 예약"})).memories == [memory]
    select.assert_not_awaited()
    # 다른 사람의 기억이 섞이면 고르는 모델에 업무를 전달하고, 실패를 빈 맥락으로 바꾸지 않는다.
    fake.records["other"] = Memory(text="민수는 오후를 선호함", source="chat:minsu")
    assert context_for(task).memories == [memory]
    request = json.loads(select.await_args.kwargs["messages"][-1].content)
    assert (request["goal"], request["constraints"]) == (task.goal, task.constraints)
    select.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        context_for(task)
