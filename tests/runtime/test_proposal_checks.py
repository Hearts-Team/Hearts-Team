"""실제 그래프와 메모리 저장소로 검증하는 읽기 전용 제안 확인."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.contracts import TaskStatus, TimeWindow
from app.contracts.interfaces import ActionConflict
from app.contracts.operations import ResourceReadError
from app.runtime import AgentRuntime, checkpoint, graph, runs
from app.runtime import checks as check_limits
from app.runtime.check_tools import CheckFindings, build_check_tools
from app.runtime.checks import CheckSelection
from mocks.check_fixtures import limits_for

from .check_fakes import CheckExample
from .run_helpers import call, script


def use_clock(monkeypatch, scene):
    clock = Mock(wraps=datetime)
    clock.now.side_effect = lambda tz: scene.clock.astimezone(tz)
    monkeypatch.setattr(graph, "datetime", clock)


async def tools_for(scene, recorded, **kwargs):
    return await build_check_tools(
        task=scene.task,
        run_id=scene.run_id,
        proposal_id=scene.basis.proposal.proposal_id,
        limits=limits_for(scene),
        proposals=scene.proposals,
        resources=scene.resources,
        calendar=scene.resources,
        phone=scene.phone,
        permissions=lambda: scene.permissions,
        now=scene.now,
        record_candidate=recorded.__setitem__,
        **kwargs,
    )


def proposal(option="confirm_within_limits"):
    return call("propose_booking", "proposal", option=option)


def test_delayed_cancellation_cannot_publish_preapproval_reads(monkeypatch):
    async def scenario():
        scene, selection, findings = CheckExample(), CheckSelection(), CheckFindings()
        monkeypatch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.05)
        release, delayed = asyncio.Event(), []

        async def pause():
            delayed.append(asyncio.current_task())
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await release.wait()

        accounts, events = scene.resources.list_accounts, scene.resources.list_events

        async def late_accounts(scope):
            await pause()
            return await accounts(scope)

        async def late_support(*args):
            if not release.is_set():
                await pause()
            raise ResourceReadError("revoked")

        async def late_calendar(scope, period):
            if period == scene.windows[0]:
                await pause()
            return await events(scope, period)

        with monkeypatch.context() as patch:
            patch.setattr(scene.resources, "list_accounts", late_accounts)
            with pytest.raises(ResourceReadError, match="unavailable"):
                await tools_for(scene, {}, selection=selection)
        assert len(delayed) == 1 and not delayed[0].done()
        # 늦은 읽기가 자리를 반납하기 전에는 새 확인을 더 쌓지 않는다.
        with monkeypatch.context() as patch:
            patch.setattr(check_limits, "MAX_PREAPPROVAL_READS", 1)
            with pytest.raises(ResourceReadError, match="unavailable"):
                await tools_for(scene, {}, selection=selection)
        release.set()
        await delayed.pop()
        assert selection == CheckSelection()

        release.clear()
        candidates = {}
        tools = await tools_for(scene, candidates, selection=selection, findings=findings)
        monkeypatch.setattr(scene.phone, "assess", late_support)
        monkeypatch.setattr(scene.resources, "list_events", late_calendar)
        model = script(
            [call("inspect_booking", "target"), call("check_availability", "free")],
            [proposal()],
            "확인하지 못했습니다.",
        )
        agent = AgentRuntime(model, tools=tools, checkpointer=checkpoint.memory_storage().saver)
        result = await agent.run(scene.task, run_id=scene.run_id)
        assert result.status == TaskStatus.COMPLETED and not candidates
        assert len(delayed) == 2 and all(not task.done() for task in delayed)
        release.set()
        await asyncio.gather(*delayed)
        assert findings.target == findings.availability == "source_unavailable"
        assert findings.support is findings.available_at is findings.recheck_offer is None
        scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize(
    "name,first", [("dental", "target"), ("dental", "calendar"), ("checkup", "both")]
)
def test_run_stops_with_verified_choices_only(monkeypatch, name, first):
    scene = CheckExample(name)
    target, calendar = call("inspect_booking", "target"), call("check_availability", "calendar")
    reads = {
        "target": [[target], [calendar]],
        "calendar": [[calendar], [target]],
        "both": [[target, calendar]],
    }
    model = script(*reads[first], [proposal()])

    async def scenario():
        candidates = {}
        tools = await tools_for(scene, candidates)
        use_clock(monkeypatch, scene)
        monkeypatch.setattr(runs, "build_model", lambda _: model)
        monkeypatch.setattr(runs.Run, "_tools", lambda _: (tools, []))
        storage = checkpoint.memory_storage()
        # 제안 접수는 별도 단계다. 기존 Run을 선제 업무로 복원해 그래프와 대기 저장을 거친다.
        record = runs.RunRecord(
            run_id=scene.run_id,
            task=scene.task,
            mode="mock",
            voice_character=None,
            approval=None,
            waiting=False,
            events=[],
            lookups=[],
            trace=None,
        )
        current = runs.Run.from_record(record, None, storage)
        current._launch()
        await current.worker
        scene.assert_read_only()
        assert current.waiting and current.approval is not None
        saved = await storage.store.aget(checkpoint.RUNS, str(scene.run_id))
        assert saved.value["approval"]["approval_id"] == str(current.approval.approval_id)
        action = current.approval.action
        assert action.arguments == {"option": "confirm_within_limits"}
        candidate = candidates[action.operation_id]
        view = candidate.render(current.approval, view_version=2)
        assert view.approval.run_id == scene.run_id
        assert scene.now() < view.approval.expires_at == current.approval.expires_at
        other = action.model_copy(update={"operation_id": uuid4()})
        with pytest.raises(ValueError):
            candidate.render(current.approval.model_copy(update={"action": other}), 2)
        assert view.approval.allowed_windows == scene.windows
        assert view.approval.disclosure_fields == scene.confirm.requirements.disclosure_fields
        assert candidate.calls[-1] == scene.confirm
        assert scene.target.destination not in str(model.ainvoke.await_args_list)
        assert "synthetic-1" not in str(saved.value)
        if name == "dental":
            assert candidate.calls == (scene.inquiry, scene.confirm)
            assert view.approval.calendar_effect == "update" and view.duration_minutes == 30
            end = scene.windows[-1].end
            req = candidate.calls[-1].requirements
            assert req.allows_window(TimeWindow(start=end - timedelta(minutes=30), end=end))
            assert not req.allows_window(
                TimeWindow(start=end - timedelta(minutes=10), end=end + timedelta(minutes=20))
            )
        else:
            assert candidate.calls == (scene.confirm,)
            assert view.approval.calendar_effect == "none" and view.calendar_before is None
        with pytest.raises(ActionConflict):
            await AgentRuntime._run_approved(tools[-1], action, False)
        scene.assert_read_only()

    asyncio.run(scenario())


def test_missing_disclosure_blocks_confirmation_but_allows_separate_inquiry(monkeypatch):
    scene = CheckExample()

    async def scenario():
        candidates = {}
        tools = await tools_for(scene, candidates)
        use_clock(monkeypatch, scene)
        scene.permissions = ()
        model = script(
            [call("inspect_booking", "target"), call("check_availability", "free")],
            [proposal()],
            [call("propose_booking", "inquiry", option="inquire_only")],
        )
        agent = AgentRuntime(model, tools=tools, checkpointer=checkpoint.memory_storage().saver)
        assert (
            await agent.run(scene.task, run_id=scene.run_id)
        ).status == TaskStatus.WAITING_APPROVAL
        approval = await agent.pending_approval(scene.run_id)
        assert model.ainvoke.await_count == 3
        candidate = candidates[approval.action.operation_id]
        assert candidate.calls == (scene.inquiry,)
        view = candidate.render(approval, 2)
        assert view.allowed_options == ("inquire_only",)
        assert view.approval.calendar_effect == "none" and not view.approval.disclosure_fields
        assert view.confirm_before is view.calendar_before is None
        scene.assert_read_only()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "case", ["incomplete", "conflict_changed", "different_sync", "wrong_target"]
)
def test_unverified_read_cannot_be_used_for_approval(case):
    scene = CheckExample()
    resources = scene.resources
    original = resources.list_events
    periods = []

    async def read(scope, period):
        periods.append(period)
        data = await original(scope, period)
        if case == "different_sync" and period == scene.target.event.window:
            scene.clock += timedelta(seconds=1)
            return data.model_copy(update={"synced_at": scene.clock})
        if case == "incomplete" and period == scene.windows[-1]:
            return data.model_copy(update={"period": scene.windows[0]})
        return data

    resources.list_events = read
    if case == "conflict_changed":
        ref = scene.basis.conflict
        key = ref.account_id, ref.event_id
        resources.events[key] = resources.events[key].model_copy(update={"revision": "r2"})
    if case == "wrong_target":
        key = scene.account.account_id, scene.target.event.event_id
        resources.events[key] = scene.target.event.model_copy(
            update={
                "window": TimeWindow(
                    start=scene.target.event.window.start,
                    end=scene.target.event.window.end + timedelta(hours=1),
                )
            }
        )

    async def scenario():
        candidates = {}
        tools = await tools_for(scene, candidates)
        model = script(
            [call("check_availability", "free")],
            [call("inspect_booking", "target")],
            [proposal()],
            "근거를 다시 확인해야 합니다.",
        )
        agent = AgentRuntime(model, tools=tools, checkpointer=checkpoint.memory_storage().saver)
        assert (await agent.run(scene.task, run_id=scene.run_id)).status == TaskStatus.COMPLETED
        assert not candidates and model.ainvoke.await_count == 4
        if case == "wrong_target":
            assert periods == list(scene.windows)
        scene.assert_read_only()

    asyncio.run(scenario())


def test_an_early_proposal_and_a_question_cannot_grant_authority():
    scene = CheckExample()

    async def scenario():
        candidates = {}
        tools = await tools_for(scene, candidates)
        assert [set(spec.tool.tool_call_schema.model_fields) for spec in tools] == [
            set(),
            set(),
            {"option"},
        ]
        model = script(
            [proposal()],
            [
                call("ask_user", "question", question="어떤 시간을 확인할까요?"),
                call("propose_booking", "again", option="confirm_within_limits"),
            ],
        )
        agent = AgentRuntime(
            model,
            tools=tools,
            checkpointer=checkpoint.memory_storage().saver,
            allow_clarification=True,
        )
        result = await agent.run(scene.task, run_id=scene.run_id)
        assert result.status == TaskStatus.WAITING_CLARIFICATION
        assert not candidates and model.ainvoke.await_count == 2
        scene.assert_read_only()

    asyncio.run(scenario())
