"""외부 계정 없이 승인 그래프와 Memory·Integration 호출 규격을 함께 확인한다."""

import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts import Action, ApprovalStatus, Scope, ToolOutcome, ToolResult
from app.contracts.interfaces import ActionConflict, ExecutionClaim
from app.runtime import checkpoint, runs
from app.runtime.executor import execute_change
from app.runtime.recovery import recover_change
from mocks.integration import FakeCalendar, FakeCalendarIntegration
from mocks.memory import FakeOperationStore
from mocks.runtime import CalendarSnapshot, calendar_change_spec

from .run_helpers import call, script, tool_result, until, use

BEFORE = "2030-04-08T14:00:00+09:00"
AFTER = "2030-04-08T15:00:00+09:00"
OTHER = "2030-04-08T16:00:00+09:00"


@pytest.fixture
def change():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    action = Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=scope,
        tool_name="update_calendar_event",
        arguments={"event_id": "e1", "changes": {"start": AFTER}},
        expected_revision="r1",
    )
    calendar = FakeCalendar({"e1": {"start": BEFORE}})
    return action, FakeOperationStore(), FakeCalendarIntegration(scope, calendar)


@pytest.mark.parametrize(
    "case,outcome,updates",
    [
        ("approve", "succeeded", 1),
        ("reject", "failed", 0),
        ("edited_elsewhere", "failed", 0),
        ("revoked", "failed", 0),
        ("response_lost", "succeeded", 1),
        ("restart_during_update", "succeeded", 1),
    ],
)
def test_calendar_approval(monkeypatch, change, case, outcome, updates):
    template, store, integration = change
    calendar = integration.calendar
    event = CalendarSnapshot(
        revision="r1", account_name="시험 계정", title="가상 면접", start=BEFORE
    )
    spec = calendar_change_spec(template.scope, {"e1": event}, store, integration)
    assert set(spec.tool.tool_call_schema.model_fields) == {"event_id", "changes"}
    model = script([call(spec.tool.name, **template.arguments)], "확인했습니다.")
    use(monkeypatch, model, spec)
    storage = checkpoint.memory_storage()
    integration.verify = AsyncMock(wraps=integration.verify)

    async def scenario():
        run = runs.Run("면접을 3시로 옮겨 줘", "mock", template.scope, storage=storage)
        await until(lambda: run.waiting)
        approved = run.approval.action
        preview = run.view().approval.preview
        assert preview.title == "일정 변경" and not preview.inputs
        view = run.view()
        assert view.task_preview.fields[0].value == "일정 변경"
        assert view.progress_preview.stage == "waiting_approval" and view.result_preview is None
        for card in (view.task_preview, view.progress_preview):
            assert "가상 면접" not in card.model_dump_json()
            assert "시험 계정" not in card.model_dump_json()
        assert [(row.label, row.before, row.value) for row in preview.fields] == [
            ("계정", None, "시험 계정"),
            ("일정", None, "가상 면접"),
            ("시작 시각", "2030년 4월 8일 14:00 (한국 시간)", "2030년 4월 8일 15:00 (한국 시간)"),
        ]
        assert all("preview" not in event for event in run.events)
        assert approved.arguments == template.arguments and approved.expected_revision == "r1"
        assert await store.lookup(approved) is None and calendar.update_calls == 0
        with pytest.raises(ValueError):
            run.decide(ApprovalStatus.APPROVED, {"event_id": "other"})
        if case == "approve":
            # 외부에서 수정할 수 없는 도구는 중첩 인자가 바뀌어도 저장된 승인 원본으로 실행한다.
            run.approval.action.arguments["changes"]["start"] = OTHER
            view.approval.action.arguments["changes"]["start"] = OTHER
            assert run.approval.action.arguments["changes"]["start"] == AFTER
        elif case == "edited_elsewhere":
            calendar.edit("e1", start=OTHER)
            await run.suspend()
            # 복원 시 원본이 이미 바뀌어도 저장한 r1을 유지해야 한다.
            use(
                monkeypatch,
                model,
                calendar_change_spec(template.scope, {"e1": "r2"}, store, integration),
            )
            run = (await runs.restore_runs(storage, None))[run.id]
            await until(lambda: run.waiting)
            assert run.approval.preview == preview
            assert run.view().task_preview == view.task_preview
            assert run.view().progress_preview == view.progress_preview
        elif case == "revoked":
            integration.can_write = False
        elif case == "response_lost":
            calendar.lose_next_response(applied=True)
        elif case == "restart_during_update":

            async def hang(action):
                calendar.update(action)
                await asyncio.Future()

            integration.update = hang

        decision = ApprovalStatus.REJECTED if case == "reject" else ApprovalStatus.APPROVED
        assert run.decide(decision)
        assert run.view().progress_preview.stage == "resuming"
        assert not run.decide(ApprovalStatus.APPROVED)
        if case == "restart_during_update":
            await until(lambda: calendar.update_calls == 1)
            await run.suspend()
            assert await store.lookup(approved) == "in_progress"
            run = (await runs.restore_runs(storage, None))[run.id]
        await until(lambda: run.worker.done())
        assert run.result is not None
        assert calendar.update_calls == updates
        assert calendar.get("e1")["start"] == (
            OTHER if case == "edited_elsewhere" else AFTER if updates else BEFORE
        )
        result = tool_result(model)
        assert result["outcome"] == outcome
        summary = run.view().result_preview
        assert summary.status == "completed" and run.view().progress_preview is None
        if case == "reject":
            assert not summary.fields and summary.notice
            assert await store.lookup(approved) is None
        else:
            assert [(f.label, f.outcome) for f in summary.fields] == [("일정 변경", outcome)]
        if case in {"response_lost", "restart_during_update"}:
            assert result["data"] == {"target_matches": True}
            assert (await recover_change(approved, store, integration)).outcome == outcome
            integration.verify.assert_awaited_once_with(approved)
        else:
            integration.verify.assert_not_awaited()

    asyncio.run(scenario())


def test_concurrent_claim_and_completed_replay(change):
    action, store, integration = change
    original = integration.update

    async def scenario():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause(current):
            entered.set()
            await resume.wait()
            return await original(current)

        integration.update = pause
        first = asyncio.create_task(execute_change(*change))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await execute_change(*change)).outcome == ToolOutcome.UNKNOWN
        resume.set()
        assert (await first).outcome == ToolOutcome.SUCCEEDED
        assert await execute_change(*change) == first.result()
        assert integration.calendar.update_calls == 1
        for other in [
            {"scope": action.scope.model_copy(update={"account_id": uuid4()})},
            {"expected_revision": "r2"},
            {"arguments": {"event_id": "other", "changes": {"start": AFTER}}},
        ]:
            with pytest.raises(ActionConflict):
                await execute_change(action.model_copy(update=other), store, integration)
        assert integration.calendar.update_calls == 1

    asyncio.run(scenario())


def test_missing_claim_and_unconfirmed_result_never_retry(change):
    action, store, integration = change

    async def scenario():
        assert (await recover_change(*change)).outcome == ToolOutcome.UNKNOWN
        assert await store.lookup(action) is None
        integration.calendar.lose_next_response(applied=False)
        assert (await execute_change(*change)).outcome == ToolOutcome.UNKNOWN
        assert (await store.lookup(action)).verdict == "not_applied"
        integration.calendar.offline = True
        assert (await execute_change(*change)).outcome == ToolOutcome.UNKNOWN
        assert integration.calendar.update_calls == 1

    asyncio.run(scenario())


def test_claim_owner_and_result_identity(change):
    action, store, integration = change

    async def scenario():
        owner = await store.try_claim(action)
        wrong = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        result = ToolResult(operation_id=action.operation_id, outcome="succeeded")
        with pytest.raises(ActionConflict):
            await store.record_result(wrong, result)
        await store.record_result(owner, result)
        with pytest.raises(ActionConflict):
            await store.record_verification(action, await integration.verify(action))
        assert await store.lookup(action) == result
        other = action.model_copy(update={"operation_id": uuid4()})
        integration.update = AsyncMock(return_value=result)
        with pytest.raises(ActionConflict):
            await execute_change(other, store, integration)
        assert await store.lookup(other) == "in_progress"

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid", ["scope", "account", "revision"])
def test_reject_untrusted_target_before_approval(monkeypatch, change, invalid):
    action, store, integration = change
    scope = action.scope
    if invalid == "account":
        scope = scope.model_copy(update={"account_id": None})
    source = scope.model_copy(update={"user_id": uuid4()}) if invalid == "scope" else scope
    versions = {"e1": " " if invalid == "revision" else "r1"}
    spec = calendar_change_spec(source, versions, store, integration)
    model = script([call(spec.tool.name, **action.arguments)], "대상을 확인해 주세요.")
    use(monkeypatch, model, spec)

    async def scenario():
        run = runs.Run("시간 변경", "mock", scope, storage=checkpoint.memory_storage())
        await until(lambda: run.worker.done())
        assert not run.waiting and run.approval is None
        assert run.result.message == "대상을 확인해 주세요."
        assert integration.calendar.update_calls == 0

    asyncio.run(scenario())


def test_store_unavailable_blocks_change(change):
    _, store, integration = change
    store.try_claim = AsyncMock(side_effect=ConnectionError)
    with pytest.raises(ConnectionError):
        asyncio.run(execute_change(*change))
    assert integration.calendar.update_calls == 0


def test_timeout_verifies_once_and_does_not_expose_evidence(change):
    _, _, integration = change

    async def timeout(action):
        integration.calendar.update(action)
        raise TimeoutError

    integration.update = timeout

    async def scenario():
        first = await execute_change(*change)
        assert first.outcome == ToolOutcome.SUCCEEDED
        assert first.data == {"target_matches": True}
        assert await execute_change(*change) == first
        assert integration.calendar.update_calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("reason", ["expired", "changed", "stopped"])
def test_change_is_checked_after_acquiring_claim(change, monkeypatch, reason):
    from app.core import approval

    template, store, integration = change
    spec = calendar_change_spec(template.scope, {"e1": "r1"}, store, integration)
    model = script([call(spec.tool.name, **template.arguments)])
    use(monkeypatch, model, spec)
    claim = store.try_claim

    async def scenario():
        run = runs.Run("면접 일정을 오후 3시로 변경해 줘", "mock", template.scope)
        await run.worker
        approved = run.approval
        assert approved is not None

        async def delay(action):
            token = await claim(action)
            if reason == "expired":
                monkeypatch.setattr(approval, "datetime", Mock(now=lambda tz: approved.expires_at))
            elif reason == "stopped":
                run.trace.stop_requested.set()
            else:
                action.arguments["changes"]["start"] = OTHER
            return token

        monkeypatch.setattr(store, "try_claim", delay)
        assert run.decide(ApprovalStatus.APPROVED)
        await run.worker
        assert integration.calendar.update_calls == 0
        assert (await store.lookup(approved.action)).outcome == ToolOutcome.FAILED
        assert model.ainvoke.await_count == 1

    asyncio.run(scenario())
