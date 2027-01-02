"""같은 도구를 선제 제안과 일반 요청에서 실행한다. 실제 모델과 외부 전송은 없다."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.contracts import (
    Action,
    ApprovalStatus,
    PushNotification,
    Scope,
    Task,
    TaskStatus,
    ToolResult,
    Verdict,
)
from app.contracts.interfaces import ActionConflict, DispatchGate, GuardedAction
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalEvidence
from app.contracts.settings import SettingChoice, SettingOption, SettingSnapshot
from app.runtime import AgentRuntime, checkpoint, runs
from app.runtime.executor import ResourceActions
from app.runtime.setting_tool import inspect_setting, setting_change_spec
from mocks.memory import FakeOperationStore
from mocks.proactivity import FakeNotificationHandoff, FakeProposalSupport
from mocks.settings import FakeSettings

from .run_helpers import call, script, tool_result, until, use

NOW = datetime(2030, 4, 8, tzinfo=UTC)
LIMIT = NOW + timedelta(minutes=5)


def setup_setting(subject="가상 월간 구독", field="자동 갱신", option="off", label="사용 안 함"):
    scope = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())
    snapshot = SettingSnapshot(
        scope=scope,
        target_ref="target-1",
        revision="r2",
        account_label="가상 계정",
        subject=subject,
        field_label=field,
        current="on",
        options=(SettingOption(key="on", label="사용 중"), SettingOption(key=option, label=label)),
        valid_until=LIMIT,
    )
    settings = FakeSettings(snapshot, now=lambda: NOW)
    store = FakeOperationStore()
    actions: GuardedAction[str, SettingSnapshot] = ResourceActions(
        reader=settings,
        writer=settings,
        verifier=settings,
        store=store,
        target_ref=lambda action: SettingChoice.model_validate(action.arguments).target_ref,
    )
    return settings, store, actions


def make_tool(snapshot, actions):
    return setting_change_spec(actions, snapshot, now=lambda: NOW, stopped=lambda: False)


def assert_setting_preview(approval, snapshot, label):
    assert approval.action.expected_revision == snapshot.revision
    assert approval.action.scope == snapshot.scope
    assert [(f.label, f.before, f.value) for f in approval.preview.fields] == [
        ("계정", None, snapshot.account_label),
        ("대상", None, snapshot.subject),
        (snapshot.field_label, "사용 중", label),
    ]


def test_newsletter_approval_from_proposal_to_notification():
    subject, field, option, label = "가상 소식지", "알림 빈도", "weekly", "주 1회"
    settings, store, actions = setup_setting(subject, field, option, label)
    original = settings.snapshot
    scope = original.scope
    proposal_id, run_id = uuid4(), uuid4()
    proposals = FakeProposalSupport(now=lambda: NOW)
    notices = FakeNotificationHandoff(now=lambda: NOW, lookup_until=LIMIT)
    task = Task(task_id=uuid4(), scope=scope, source="proactive", goal=f"{field} 변경을 확인해 줘")

    async def scenario():
        proposals.add(
            scope,
            ProposalEvidence(
                proposal=dict(
                    proposal_id=proposal_id,
                    kind="resource_changed",
                    message=task.goal,
                    expires_at=LIMIT,
                ),
                state="active",
                problem_ref="notice-1",
                problem_started_at=NOW,
                basis_revision="p1",
                hold_state="clear",
                source=dict(
                    event_id=uuid4(),
                    resource_id=original.target_ref,
                    revision=original.revision,
                    source="sample",
                    occurred_at=NOW,
                    facts=dict(subject=subject),
                ),
                reoffer_until=LIMIT,
                reference_until=LIMIT,
                history_complete_since=NOW,
                history_complete_until=LIMIT,
            ),
        )
        item = await proposals.inspect(scope, proposal_id)
        assert item.can_start(NOW)
        assert await proposals.hold(scope, proposal_id, item.problem_ref, "accepted") == "held"
        snapshot = await inspect_setting(
            actions,
            scope=scope,
            target_ref=item.source.resource_id,
            now=lambda: NOW,
            expected_revision=item.source.revision,
        )
        spec = make_tool(snapshot, actions)
        assert set(spec.tool.tool_call_schema.model_fields) == {"option_id"}
        model = script([call(spec.tool.name, option_id=option)], "확인했습니다.")
        runtime = AgentRuntime(model, tools=[spec], checkpointer=InMemorySaver())
        assert (await runtime.run(task, run_id=run_id)).status == TaskStatus.WAITING_APPROVAL
        approval = await runtime.pending_approval(run_id)
        action = approval.action
        assert_setting_preview(approval, original, label)
        assert action.task_id == task.task_id
        assert settings.update_calls == 0 and await store.lookup(action) is None
        receipt = await notices.submit(
            scope,
            PushNotification(kind="approval", reference_id=approval.approval_id, expires_at=LIMIT),
            result_version=None,
        )
        assert receipt.status == "accepted"
        decision = approval.model_copy(update={"status": ApprovalStatus.APPROVED})
        result = await runtime.run(task, run_id=run_id, decision=decision)
        assert result.status == TaskStatus.COMPLETED
        assert settings.update_calls == settings.verify_calls == 1
        assert settings.snapshot.current == option
        assert (await store.lookup(action)).verdict == Verdict.APPLIED
        assert tool_result(model)["data"] == {"target_matches": True}
        assert tool_result(model)["outcome"] == "succeeded"
        await proposals.resolve(scope, proposal_id)
        push = PushNotification(kind="result", reference_id=run_id, expires_at=LIMIT)
        receipt = await notices.submit(scope, push, result_version=1)
        assert await notices.lookup(scope, receipt.key) == receipt
        assert len(notices.accepted) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["expire", "lost", "revoked", "restart", "unknown"])
def test_decision_and_recovery_follow_the_original_action(monkeypatch, case):
    settings, store, actions = setup_setting()
    snapshot = settings.snapshot
    spec = make_tool(snapshot, actions)
    model = script([call(spec.tool.name, option_id="off")], "결과를 확인했습니다.")
    use(monkeypatch, model, spec)
    storage = checkpoint.memory_storage()

    async def scenario():
        run = runs.Run("자동 갱신을 꺼 줘", "mock", snapshot.scope, storage=storage)
        await until(lambda: run.waiting)
        action = run.approval.action
        assert_setting_preview(run.approval, snapshot, "사용 안 함")
        assert settings.update_calls == 0
        assert await store.lookup(action) is None
        with pytest.raises(ValueError):
            run.decide(ApprovalStatus.APPROVED, {"option_id": "on"})
        if case == "revoked":
            settings.can_write = False
        if case == "lost":
            settings.lose_response = True
        if case in {"restart", "unknown"}:
            verify = settings.verify

            async def interrupt(current):
                if case == "restart":
                    await asyncio.Future()
                raise ResourceReadError("unavailable")

            settings.verify = interrupt
        decision = ApprovalStatus.EXPIRED if case == "expire" else ApprovalStatus.APPROVED
        assert run.decide(decision)
        assert not run.decide(ApprovalStatus.APPROVED)
        if case == "restart":
            await until(lambda: settings.update_calls == 1)
            await run.suspend()
            assert (await store.lookup(action)).outcome == "unknown"
            settings.verify = verify
            settings.inspect_target = AsyncMock(side_effect=ResourceReadError("unavailable"))
            use(monkeypatch, model, make_tool(snapshot, actions))
            run = (await runs.restore_runs(storage, None))[run.id]
            settings.inspect_target.assert_not_awaited()
        if case == "unknown":
            await until(lambda: run.waiting)
            assert run.approval.recovery_reason == "unknown_outcome"
            assert run.approval.action == action
            assert (await store.lookup(action)).outcome == "unknown"
            assert run.decide(ApprovalStatus.APPROVED)
        await until(lambda: run.worker.done())
        outcome = tool_result(model)["outcome"]
        if case in {"expire", "revoked"}:
            assert outcome == "failed" and settings.update_calls == 0
            if case == "expire":
                assert await store.lookup(action) is None
        else:
            if case == "unknown":
                assert outcome == "unknown" and settings.update_calls == 1
                settings.verify = verify
                assert (await actions.recover(action)).outcome == "succeeded"
            else:
                assert outcome == "succeeded"
            assert (await store.lookup(action)).verdict == Verdict.APPLIED
            assert settings.update_calls == settings.verify_calls == 1
            assert settings.snapshot.current == "off"

    asyncio.run(scenario())


def test_reject_stale_proposal_unknown_values_and_model_supplied_authority():
    settings, store, actions = setup_setting()
    original = settings.snapshot
    spec = make_tool(original, actions)
    with pytest.raises(ResourceReadError, match="incomplete"):
        asyncio.run(
            inspect_setting(
                actions,
                scope=original.scope,
                target_ref=original.target_ref,
                expected_revision="r1",
                now=lambda: NOW,
            )
        )
    for value in ("on", "other", False):
        with pytest.raises(ValueError):
            spec.prepare({"option_id": value})
    expired = setting_change_spec(actions, original, now=lambda: LIMIT, stopped=lambda: False)
    with pytest.raises(ValueError):
        expired.prepare({"option_id": "off"})

    async def scenario():
        request = call(
            spec.tool.name,
            option_id="off",
            target_ref="other",
            send_before=(LIMIT + timedelta(days=1)).isoformat(),
        )
        runtime = AgentRuntime(script([request]), tools=[spec], checkpointer=InMemorySaver())
        run_id = uuid4()
        task = Task(task_id=uuid4(), scope=original.scope, source="user", goal="자동 갱신 끄기")
        await runtime.run(task, run_id=run_id)
        action = (await runtime.pending_approval(run_id)).action
        choice = SettingChoice.model_validate(action.arguments)
        assert choice.target_ref == original.target_ref and choice.send_before == LIMIT
        assert await store.lookup(action) is None and settings.update_calls == 0

    asyncio.run(scenario())


def approved_action(snapshot):
    return Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=snapshot.scope,
        tool_name="change_setting",
        arguments=SettingChoice(
            target_ref=snapshot.target_ref, option_id="off", send_before=LIMIT
        ).model_dump(mode="json"),
        expected_revision=snapshot.revision,
    )


def test_saved_success_response_alone_never_proves_a_guarded_change():
    settings, store, actions = setup_setting()
    action = approved_action(settings.snapshot)
    gate = DispatchGate(send_before=LIMIT, stopped=lambda: False)

    async def scenario():
        claim = await store.try_claim(action)
        await store.record_result(
            claim, ToolResult(operation_id=action.operation_id, outcome="succeeded")
        )
        settings.verify = AsyncMock(side_effect=ResourceReadError("not_found"))
        assert (await actions.recover(action)).outcome == "unknown"
        assert (await actions.invoke(action, gate=gate)).outcome == "unknown"
        assert settings.verify.await_count == 2
        assert settings.update_calls == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["record_result", "record_verification"])
def test_already_verified_outcome_wins_a_race_but_conflicts_are_not_ignored(stage):
    settings, store, actions = setup_setting()
    action = approved_action(settings.snapshot)
    gate = DispatchGate(send_before=LIMIT, stopped=lambda: False)
    record = getattr(store, stage)
    save = store.record_verification

    async def race(*args):
        await save(action, await settings.verify(action))
        await record(*args)

    async def scenario():
        setattr(store, stage, race)
        assert (await actions.invoke(action, gate=gate)).outcome == "succeeded"
        assert (await actions.recover(action)).data == {"target_matches": True}
        assert settings.update_calls == 1
        with pytest.raises(ActionConflict):
            await actions.recover(action.model_copy(update={"expected_revision": "other"}))

    asyncio.run(scenario())
