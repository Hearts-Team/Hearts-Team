"""승인과 확정 보고 뒤 별도 요청된 일정 변경 한 건의 전송·조회 경계."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts import Action, TimeWindow, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.booking import CallEvidence
from app.contracts.interfaces import DispatchGate
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem
from app.proactivity.store import StoredProposal
from app.runtime.check_calendar import (
    CalendarRead,
    _matches_interval,
    invoke_calendar,
    verify_calendar,
)
from app.runtime.check_requests import CheckInputs
from app.runtime.grants import authorize_request, select_option
from app.runtime.proposal_source import StoredProposalSource
from app.runtime.recovery import recover_change
from mocks.memory import FakeOperationStore

from .check_fakes import CheckExample
from .test_check_grants import candidate_for
from .test_proposal_checks import limits_for


class CalendarCase:
    def __init__(self, *, reference_minutes=None):
        scene = self.scene = CheckExample()
        # 제안과 승인 입력은 닫혔지만 승인한 C의 기한은 남아 있는 늦은 보고다.
        proposal = scene.basis.proposal.model_copy(
            update={"expires_at": scene.now() + timedelta(minutes=25)}
        )
        basis = scene.basis = scene.basis.model_copy(
            update={"proposal": proposal, "hold_state": "accepted"}
        )
        if reference_minutes is not None:
            basis = scene.basis = basis.model_copy(
                update={"reference_until": scene.now() + timedelta(minutes=reference_minutes)}
            )
        scene.proposals.add(scene.scope, basis)
        saved, decision = candidate_for(scene)
        grant = select_option(saved, decision, scene.now())
        phone = Action(
            operation_id=saved.operation_id,
            task_id=saved.task_id,
            scope=scene.scope,
            tool_name="propose_booking",
            arguments=scene.confirm.model_dump(mode="json"),
        )
        raw = scene.raw["report"]
        report = CallEvidence.model_validate(raw | {"operation_id": saved.operation_id})
        observed = scene.now() + timedelta(minutes=32)
        self.request = dict(
            grant=grant,
            candidate=saved,
            phone_action=phone,
            evidence=report,
            arguments={"start": raw["start"], "end": raw["end"]},
            now=observed,
            entered_at=scene.now(),
            observed_at=observed,
            operation_id=uuid4(),
        )
        self.action = authorize_request(**self.request)
        limits = limits_for(scene)
        scene.clock = observed
        self.entered_at = scene.now()
        self.resources = scene.resources
        del self.resources.update_guarded, self.resources.verify
        store = Mock()
        store.get_proposal.return_value = StoredProposal(
            proposal, basis.source.event_id, basis.conflict, None, None
        )
        source = StoredProposalSource(
            store=store,
            evidence=scene.proposals,
            resources=scene.resources,
            calendar=scene.resources,
            limits=limits,
            now=scene.now,
        )
        self.store = FakeOperationStore(now=scene.now)
        self.authorized = AsyncMock(return_value=True)
        self.dispatch = []
        self.stopped = False
        self.gate = DispatchGate(send_before=scene.calendar_before, stopped=lambda: self.stopped)
        self.inputs = CheckInputs(
            proposals=source,
            resources=scene.resources,
            calendar=scene.resources,
            phone=scene.phone,
            limits=limits,
            permissions=lambda: scene.permissions,
        )
        self.args = (self.action, grant, saved, self.inputs)

    async def invoke(self, recover=False):
        self.read = CalendarRead(
            grant=self.request["grant"],
            inputs=self.inputs,
            entered_at=self.entered_at,
            now=self.scene.now,
            read_until=min(
                self.scene.target.calendar_support.recheck.available_until,
                self.scene.basis.reference_until,
            ),
        )
        return await invoke_calendar(
            self.action,
            self.request["candidate"],
            self.store,
            self.gate,
            read=self.read,
            recover=recover,
            authorized=self.authorized if not recover else None,
            record_dispatch=self.dispatch.append,
        )


def test_bind_only_the_confirmed_interval_of_the_approved_call():
    case = CalendarCase()
    action, request, scene = case.action, case.request, case.scene
    assert scene.scope.account_id is None and action.scope.account_id == scene.account.account_id
    assert action.expected_revision == scene.target.event.revision
    assert action.arguments == {
        "event_id": scene.target.event.event_id,
        "changes": request["arguments"],
    }
    arguments = request["arguments"]
    report = request["evidence"]
    deadline = request["grant"].phone.requirements.confirm_before
    assert report.confirmed_at == deadline - timedelta(seconds=1)
    assert request["observed_at"] == deadline + timedelta(minutes=1) < scene.calendar_before
    # 같은 허용 구간과 길이라도 11시 확정을 10시로 바꿀 수 없다.
    other_slot = {"start": "2030-04-12T10:00:00+09:00", "end": "2030-04-12T10:30:00+09:00"}
    assert request["grant"].phone.requirements.allows_window(TimeWindow(**other_slot))
    for changed in (
        {"operation_id": report.operation_id},
        {"arguments": arguments | {"event_id": scene.basis.conflict.event_id}},
        {"arguments": other_slot},
        {"arguments": arguments | {"end": "2030-04-12T12:00:00+09:00"}},
        {"evidence": report.model_copy(update={"operation_id": uuid4()})},
        {"evidence": report.model_copy(update={"confirmed_at": deadline})},
        {"evidence": report.model_copy(update={"confirmed_at": deadline + timedelta(seconds=1)})},
        {"evidence": report.model_copy(update={"confirmed_at": None})},
        {"evidence": report.model_copy(update={"start": None, "end": None})},
        {"now": scene.calendar_before},
        {"grant": request["grant"].model_copy(update={"calendar": None})},
    ):
        with pytest.raises(ValueError):
            authorize_request(**(request | changed))
    assert authorize_request(**request) == action
    # 기존 증거에 계정·일정 식별자도 들어 있으면 원래 작업과 모두 일치해야 한다.
    proof = _observation(case)
    assert _matches_interval(action, proof)
    proof.evidence.update(
        account_id=str(action.scope.account_id), event_id=action.arguments["event_id"]
    )
    assert _matches_interval(action, proof)
    for field in ("account_id", "event_id"):
        mismatch = proof.model_copy(update={"evidence": proof.evidence | {field: str(uuid4())}})
        assert not _matches_interval(action, mismatch)
    scene.assert_read_only()


def test_late_report_and_lost_response_require_both_boundaries_even_during_recovery():
    case = CalendarCase()
    scene, resources = case.scene, case.resources
    resources.lose_response = True
    verify = resources.verify

    async def missing_end(action):
        check = await verify(action)
        del check.evidence["end"]
        return check

    async def scenario():
        with pytest.raises(StaleProblem):
            await case.inputs.proposals.inspect(scene.scope, scene.basis.proposal.proposal_id)
        await verify_calendar(*case.args, scene.now)
        resources.verify = missing_end
        assert (await case.invoke()).outcome == ToolOutcome.UNKNOWN
        resources.verify = verify
        scene.clock = scene.calendar_before
        confirmed = await case.invoke(recover=True)
        assert confirmed.outcome == ToolOutcome.SUCCEEDED
        assert confirmed.data == {"target_matches": True}
        resources.revoked.add(scene.account.account_id)
        assert (await case.invoke(recover=True)).outcome == ToolOutcome.UNKNOWN
        resources.revoked.clear()
        assert await case.invoke(recover=True) == confirmed
        scene.clock = scene.target.calendar_support.recheck.available_until
        assert (await case.invoke(recover=True)).outcome == ToolOutcome.UNKNOWN
        assert resources.update_calls == 1 and resources.verify_calls == 2

    asyncio.run(scenario())


def test_claim_loss_new_conflict_or_stop_before_send_never_reopens_the_write():
    async def scenario(case, reason):
        scene, resources = case.scene, case.resources
        await verify_calendar(*case.args, scene.now)
        claim = case.store.try_claim

        async def after_claim(action):
            result = await claim(action)
            if reason == "conflict":
                event = scene.target.event.model_copy(
                    update={
                        "event_id": "new",
                        "window": TimeWindow.model_validate(action.arguments["changes"]),
                    }
                )
                resources.events[action.scope.account_id, event.event_id] = event
            if reason == "revoke":
                resources.revoked.add(action.scope.account_id)
            if reason == "revision":
                key = action.scope.account_id, action.arguments["event_id"]
                resources.events[key] = scene.target.event.model_copy(update={"revision": "new"})
            return result

        async def before_send():
            if reason == "stop":
                case.stopped = True
            if reason == "expire":
                scene.clock = scene.calendar_before

        case.store.try_claim = AsyncMock(side_effect=after_claim)
        case.store.lose_next_claim_reply = reason == "lost"
        case.authorized.return_value = reason != "cancelled"
        resources.before_send = before_send
        result = await case.invoke()
        expected = ToolOutcome.UNKNOWN if reason == "lost" else ToolOutcome.FAILED
        assert result.outcome == expected
        resources.revoked.clear()
        case.stopped = False
        assert (await case.invoke(recover=True)).outcome == expected
        assert case.dispatch == ([] if reason == "lost" else ["not_sent"])
        case.store.try_claim.assert_awaited_once()
        assert resources.update_calls == 0

    for reason in ("lost", "conflict", "revoke", "revision", "cancelled", "stop", "expire"):
        asyncio.run(scenario(CalendarCase(), reason))


def _observation(case):
    return Verification(
        operation_id=case.action.operation_id,
        verdict=Verdict.APPLIED,
        checked_at=case.scene.now(),
        evidence={"revision": "changed", **case.action.arguments["changes"]},
    )


def test_observations_outside_execution_or_older_than_latest_never_confirm_a_change():
    async def scenario(case):
        scene, resources, store = case.scene, case.resources, case.store
        action = case.action
        resources.update_guarded = AsyncMock(side_effect=TimeoutError)
        check = _observation(case)
        resources.verify = AsyncMock()
        for days in (-1, 1):
            bad = check.model_copy(update={"checked_at": scene.now() + timedelta(days=days)})
            resources.verify.return_value = bad
            assert (await case.invoke(recover=days == 1)).outcome == ToolOutcome.UNKNOWN
            # 특히 미래 시각이 남으면 올바른 후속 근거의 저장까지 막힌다.
            assert isinstance(await store.lookup(action), ToolResult)
        scene.clock += timedelta(seconds=10)
        newer = _observation(case).model_copy(update={"verdict": Verdict.NOT_APPLIED})
        await store.record_verification(action, newer)
        resources.verify.return_value = check
        assert (await case.invoke(recover=True)).outcome == ToolOutcome.UNKNOWN
        assert await store.lookup(action) == newer
        resources.update_guarded.assert_awaited_once()
        assert resources.update_calls == 0
        scene.clock += timedelta(seconds=10)
        resources.verify.return_value = _observation(case)
        assert (await case.invoke(recover=True)).outcome == ToolOutcome.SUCCEEDED
        assert await store.lookup(action) == resources.verify.return_value

    asyncio.run(scenario(CalendarCase()))


def test_reference_deadline_and_access_apply_through_write_and_first_verification():
    async def scenario(case, stage):
        scene, resources = case.scene, case.resources
        until = scene.basis.reference_until
        policy, before = await verify_calendar(*case.args, scene.now)
        assert policy.available_until == until and before == min(until, scene.calendar_before)
        assert resources.valid_until > until
        send, verify = resources.update_guarded, resources.verify

        async def before_send():
            if stage == "write":
                scene.clock = until

        async def delayed_send(*args, **kwargs):
            result = await send(*args, **kwargs)
            if stage == "after_send":
                scene.clock = until
            return result

        async def delayed_verification(action):
            result = await verify(action)
            if stage == "verify":
                scene.clock = until
            elif stage == "revoke":
                resources.revoked.add(scene.account.account_id)
            return result

        resources.before_send = before_send
        resources.update_guarded = delayed_send
        resources.verify = delayed_verification
        result = await case.invoke()
        assert result.outcome == (ToolOutcome.FAILED if stage == "write" else ToolOutcome.UNKNOWN)
        assert resources.update_calls == int(stage != "write")
        assert resources.verify_calls == int(stage in ("verify", "revoke"))
        assert case.read.attempted == bool(resources.verify_calls)
        assert isinstance(await case.store.lookup(case.action), ToolResult)
        assert (await case.invoke(recover=True)).outcome == ToolOutcome.UNKNOWN
        assert resources.verify_calls == int(stage in ("verify", "revoke"))

    for stage in ("write", "after_send", "verify", "revoke"):
        case = CalendarCase(reference_minutes=35 if stage == "write" else 45)
        asyncio.run(scenario(case, stage))


def test_stored_and_racing_success_require_valid_proof_and_access_at_lookup():
    async def scenario(case, *, race, expired):
        scene, store, action = case.scene, case.store, case.action
        proof = _observation(case)
        if not expired:
            proof = proof.model_copy(update={"checked_at": scene.now() + timedelta(days=1)})
        if race:
            # 전송 응답을 기록하는 동안 다른 조회가 먼저 확정한 경우다.
            record = store.record_result

            async def competing(claim, result):
                await store.record_verification(action, proof)
                await record(claim, result)

            store.record_result = competing
        else:
            await store.try_claim(action)
            await store.record_verification(action, proof)
        operation = "lookup" if race else "try_claim"
        read = getattr(store, operation)

        async def delayed(request):
            saved = await read(request)
            if expired:
                scene.clock = scene.basis.reference_until
            return saved

        setattr(store, operation, delayed)
        case.resources.update_guarded = AsyncMock(side_effect=TimeoutError)
        case.resources.verify = AsyncMock(side_effect=ResourceReadError("incomplete"))
        assert (await case.invoke()).outcome == ToolOutcome.UNKNOWN
        assert case.resources.update_guarded.await_count == int(race)
        assert case.resources.verify.await_count == int(not race and not expired)

    for race in (False, True):
        for expired in (False, True):
            asyncio.run(scenario(CalendarCase(reference_minutes=45), race=race, expired=expired))


def test_recheck_stops_when_access_is_lost_or_lease_expires_between_reads():
    async def scenario(case):
        store, calendar, action = case.store, case.resources, case.action
        await store.try_claim(action)
        store.record_verification = AsyncMock(wraps=store.record_verification)
        calendar.verify = AsyncMock()
        args = action, store, calendar
        guard = dict(proof=_matches_interval, read_allowed=lambda: not case.stopped)
        for code in ("revoked", "not_found"):
            calendar.verify.side_effect = ResourceReadError(code)
            with pytest.raises(ResourceReadError, match=code):
                await recover_change(*args, **guard)
            assert (await recover_change(*args)).outcome == ToolOutcome.UNKNOWN

        async def late_lookup(request):
            case.stopped = True
            return "in_progress"

        async def late_check(request):
            case.stopped = True
            return _observation(case)

        lookup = store.lookup
        store.lookup = late_lookup
        calendar.verify.reset_mock()
        with pytest.raises(TimeoutError):
            await recover_change(*args, **guard)
        calendar.verify.assert_not_awaited()
        store.lookup, case.stopped = lookup, False
        calendar.verify.side_effect = late_check
        with pytest.raises(TimeoutError):
            await recover_change(*args, **guard)
        store.record_verification.assert_not_awaited()
        assert await lookup(action) == "in_progress"

    asyncio.run(scenario(CalendarCase()))


def test_recheck_racing_original_success_uses_only_complete_interval_and_keeps_first_result():
    async def scenario(case, missing_end):
        store, calendar, action = case.store, case.resources, case.action
        claim = await store.try_claim(action)
        original = ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.SUCCEEDED)

        async def verify(request):
            assert request == action
            await store.record_result(claim, original)
            check = _observation(case)
            if missing_end:
                del check.evidence["end"]
            return check

        calendar.verify = verify
        result = await recover_change(
            action,
            store,
            calendar,
            require_proof=True,
            proof=_matches_interval,
            read_allowed=lambda: True,
        )
        assert result.outcome == (ToolOutcome.UNKNOWN if missing_end else ToolOutcome.SUCCEEDED)
        assert result.data.get("target_matches") is (None if missing_end else True)
        assert await store.lookup(action) == original
        assert calendar.update_calls == 0

    for missing_end in (True, False):
        asyncio.run(scenario(CalendarCase(), missing_end))
