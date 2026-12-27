"""외부 발신 없이 승인 범위와 통화 사실을 구분한다."""

import json
from asyncio import Event, create_task, run, wait_for
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Action, Scope, TimeWindow
from app.contracts.booking import (
    ApprovedCall,
    BookingReadError,
    CallEvidence,
    CallRequirements,
    CallSupport,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from mocks.interaction import FakeBookingPhone

SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4())
EXAMPLE = Path(__file__).parents[1] / "examples/notifications/booking/dental-evidence.json"
SCENE = json.loads(EXAMPLE.read_text(encoding="utf-8"))
SUPPORT = CallSupport.model_validate(SCENE["support"])
ORIGINAL = ApprovedCall.model_validate(SCENE["approved_call"])
# 통화 중 발신 마감이 먼저 지난 상황도 검증한다.
CONFIRM = ORIGINAL.requirements.confirm_before
DIAL = CONFIRM - timedelta(minutes=1)
NOW = DIAL - timedelta(minutes=1)
REQ = ORIGINAL.requirements.model_copy(update={"dial_before": DIAL})
CALL = ApprovedCall(requirements=REQ, disclosures=ORIGINAL.disclosures)
NAME = CALL.disclosures[0]
GATE = DispatchGate(send_before=DIAL, stopped=lambda: False)
TARGET = REQ.model_dump(include={"branch_ref", "service_ref", "target_ref"})
END = REQ.windows[-1].end
SLOT = TimeWindow(start=END - timedelta(minutes=REQ.duration_minutes), end=END)


def action_for(call=CALL):
    return Action(
        scope=SCOPE,
        task_id=uuid4(),
        operation_id=uuid4(),
        tool_name="fake_call",
        arguments=call.model_dump(mode="json"),
    )


async def authorize(action):
    return action.scope == SCOPE and action.tool_name == "fake_call"


def report_for(action, **changes):
    return CallEvidence.model_validate(
        SCENE["report"] | {"operation_id": action.operation_id} | changes
    )


def test_inquiry_has_no_identity_or_confirmation():
    inquiry = CallRequirements.model_validate(
        REQ.model_dump()
        | dict(
            target_ref=None,
            mode="inquire_only",
            purpose="availability",
            disclosure_fields=(),
            confirm_before=None,
        )
    )
    for update in (
        {"target_ref": "visit"},
        {"disclosure_fields": ["name"]},
        {"confirm_before": CONFIRM},
    ):
        with pytest.raises(ValidationError):
            CallRequirements.model_validate(inquiry.model_dump() | update)
    with pytest.raises(ValidationError):
        ApprovedCall(requirements=inquiry, disclosures=(NAME,))
    with pytest.raises(ValidationError):
        ApprovedCall(requirements=REQ, disclosures=(NAME, NAME))
    with pytest.raises(ValidationError):
        CallRequirements.model_validate(REQ.model_dump() | {"purpose": "book"})
    call = ApprovedCall(requirements=inquiry, disclosures=())
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    support = CallSupport.model_validate(
        SUPPORT.model_dump()
        | dict(
            enforces=("destination", "dial_deadline", "stop", "disclosure", "inquiry_only"),
            reports=("dispatch", "answer"),
        )
    )
    phone.register(call, support)
    assert run(phone.assess(SCOPE, inquiry)).allows(inquiry, NOW)
    assert not support.allows(REQ, NOW)
    action = action_for(call)
    run(phone.invoke(action, gate=GATE))
    assert not run(phone.can_confirm(action, SLOT, **(TARGET | {"target_ref": None})))


@pytest.mark.parametrize(
    "missing", ["confirmation_time", "interval", "disclosure", "whole_window", "stop", "recheck"]
)
def test_missing_control_or_proof_closes_option_before_dial(missing):
    support = CallSupport.model_validate(
        SUPPORT.model_dump()
        | dict(
            enforces=[x for x in SUPPORT.enforces if x != missing],
            reports=[x for x in SUPPORT.reports if x != missing],
            recheck=None if missing == "recheck" else SUPPORT.recheck,
        )
    )
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    phone.register(CALL, support)
    assert not run(phone.assess(SCOPE, REQ)).allows(REQ, NOW)
    action = action_for()
    result = run(phone.invoke(action, gate=GATE))
    assert CallEvidence.from_result(action, result).dispatch == "not_sent"
    assert phone.dial_count == 0


@pytest.mark.parametrize("now,stopped,reason", [(DIAL, False, "expired"), (NOW, True, "stopped")])
def test_interrupted_before_send_cannot_retry(now, stopped, reason):
    phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=authorize)
    phone.register(CALL, SUPPORT)
    action = action_for()
    gate = DispatchGate(send_before=DIAL, stopped=lambda: stopped)
    result = run(phone.invoke(action, gate=gate))
    assert CallEvidence.from_result(action, result).reason == reason
    with pytest.raises(ValueError):
        CallEvidence.from_result(action, result.model_copy(update={"execution_confirmed": True}))
    assert run(phone.recover(action)) == result
    with pytest.raises(ActionConflict):
        run(phone.invoke(action, gate=GATE))
    assert phone.dial_count == 0


def test_confirm_boundary_and_late_report_with_original_action_only():
    now = NOW
    stopped = False
    phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=authorize)
    phone.register(CALL, SUPPORT)
    assert run(phone.assess(SCOPE, REQ)).allows(REQ, now)
    assert phone.dial_count == 0
    action = action_for()
    gate = DispatchGate(send_before=DIAL, stopped=lambda: stopped)
    result = run(phone.invoke(action, gate=gate))
    assert CallEvidence.from_result(action, result).report == "pending"
    now = CONFIRM - timedelta(seconds=1)
    assert run(phone.can_confirm(action, SLOT, **TARGET))
    for update in ({"status": "unsupported"}, {"valid_until": now}):
        phone.register(CALL, SUPPORT.model_copy(update=update))
        assert not run(phone.can_confirm(action, SLOT, **TARGET))
    phone.register(CALL, SUPPORT)
    assert not run(phone.can_confirm(action, SLOT, **(TARGET | {"target_ref": "other"})))
    late = TimeWindow(start=SLOT.start + timedelta(seconds=1), end=SLOT.end + timedelta(seconds=1))
    assert not run(phone.can_confirm(action, late, **TARGET))
    stopped = True
    assert not run(phone.can_confirm(action, SLOT, **TARGET))
    stopped = False
    now = CONFIRM
    assert not run(phone.can_confirm(action, SLOT, **TARGET))
    now += timedelta(minutes=1)
    report = report_for(action)
    phone.publish(action, report)
    recovered = run(phone.recover(action))
    evidence = CallEvidence.from_result(action, recovered)
    assert evidence == report and evidence.meets_deadline(action)
    assert NAME.value_ref not in recovered.model_dump_json()
    with pytest.raises(BookingReadError):
        run(phone.recover(action))  # 조회 간격 전
    changed = action.model_copy(deep=True)
    changed.arguments["requirements"]["contact_ref"] = "contact-v2"
    with pytest.raises(ActionConflict):
        run(phone.recover(changed))
    with pytest.raises(ActionConflict):
        run(phone.invoke(action, gate=GATE))
    assert phone.dial_count == 1


def test_recovery_only_and_conflicting_report_version():
    now = NOW
    phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=authorize)
    action = action_for()
    report = report_for(action, confirmed_at=NOW, report_version=2)
    phone.register(CALL, SUPPORT, report)
    missing = action_for()
    unknown = CallEvidence.from_result(missing, run(phone.recover(missing)))
    assert unknown.dispatch == "unknown" and phone.dial_count == 0
    first = run(phone.invoke(action, gate=GATE))
    assert CallEvidence.from_result(action, first) == report
    phone.publish(action, report)
    phone.publish(action, report_for(action, confirmed_at=NOW, report_version=1, end=None))
    assert run(phone.recover(action)) == first
    with pytest.raises(ValueError):
        CallEvidence.from_result(missing, first)
    other = Scope(user_id=uuid4(), assistant_id=SCOPE.assistant_id)
    with pytest.raises(BookingReadError, match="not_found"):
        run(phone.recover(action.model_copy(update={"scope": other})))
    phone.publish(action, report_for(action, confirmed_at=NOW, report_version=2, end=None))
    now += timedelta(seconds=SUPPORT.recheck.min_interval_seconds)
    disputed = run(phone.recover(action))
    assert disputed.execution_confirmed and disputed.outcome == "unknown"
    assert CallEvidence.from_result(action, disputed).report == "unavailable"
    with pytest.raises(ActionConflict):
        phone.publish(action, report)
    assert phone.dial_count == 1


def test_deadline_proof_is_bound_to_operation_report_and_cutoff():
    action = action_for()
    report = report_for(action, confirmed_at=None)
    proof = dict(
        operation_id=action.operation_id,
        report_ref=report.report_ref,
        report_version=report.report_version,
        confirm_before=CONFIRM,
        evidence_ref="proof",
    )
    evidence = report_for(action, confirmed_at=None, proof=proof)
    assert evidence.meets_deadline(action)
    assert not evidence.meets_deadline(action_for())
    assert not report.meets_deadline(action)
    for when in (CONFIRM, CONFIRM + timedelta(seconds=1)):
        assert not report_for(action, confirmed_at=when, proof=proof).meets_deadline(action)
    for change in ({"report_ref": "other"}, {"report_version": 2}, {"operation_id": uuid4()}):
        with pytest.raises(ValidationError):
            report_for(action, proof=proof | change)
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    phone.register(CALL, SUPPORT, evidence)
    with pytest.raises(ActionConflict):
        run(phone.invoke(action_for(), gate=GATE))
    first = run(phone.invoke(action, gate=GATE))
    with pytest.raises(ActionConflict):
        phone.publish(
            action,
            report_for(
                action,
                report_version=2,
                start=SLOT.start,
                end=SLOT.end,
                confirmed_at=None,
                proof=proof | {"report_version": 2},
            ),
        )
    assert run(phone.recover(action)) == first


@pytest.mark.parametrize(
    "changes",
    [
        {"report": "pending"},
        {"report": "unavailable"},
        {"dispatch": "not_sent"},
        {"dispatch": "unknown"},
        {"report_ref": None},
        {"operation_id": None},
        {"answer": "alternatives"},
        {"answer": "declined"},
        {"effect": "unchanged"},
        {"reason": "denied"},
    ],
)
def test_unsubstantiated_reports_are_rejected(changes):
    with pytest.raises(ValidationError):
        report_for(action_for(), **changes)


@pytest.mark.parametrize("reason", [None, "denied", "expired", "stopped", "unsupported"])
def test_authorization_reserves_the_original_call_and_rechecks_before_send(reason):
    async def scenario():
        pending = Event()
        resume = Event()
        now, stopped = NOW, False
        action = action_for()
        original = action.model_copy(deep=True)

        async def check(snapshot):
            assert snapshot == original
            pending.set()
            await resume.wait()
            return reason != "denied"

        phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=check)
        phone.register(CALL, SUPPORT)
        gate = DispatchGate(send_before=DIAL, stopped=lambda: stopped)
        task = create_task(phone.invoke(action, gate=gate))
        await wait_for(pending.wait(), timeout=1)
        with pytest.raises(ActionConflict):
            await phone.invoke(original, gate=gate)
        if reason == "expired":
            now = DIAL
        if reason == "stopped":
            stopped = True
        if reason == "unsupported":
            phone.register(CALL, SUPPORT.model_copy(update={"status": "unavailable"}))
        resume.set()
        evidence = CallEvidence.from_result(original, await task)
        assert evidence.reason == reason
        assert evidence.dispatch == ("not_sent" if reason else "sent")
        assert phone.dial_count == (0 if reason else 1)

    run(scenario())


def test_unknown_dispatch_can_only_recover_the_original_providers_report():
    action, other = action_for(), action_for()
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    pending = CallEvidence(
        dispatch="unknown",
        report="pending",
        target_match="unknown",
        effect="unknown",
        answer="unknown",
        alternatives=(),
    )
    phone.register(CALL, SUPPORT, pending)
    first = run(phone.invoke(action, gate=GATE))
    assert first.outcome == "unknown" and not first.execution_confirmed
    with pytest.raises(ValueError):
        CallEvidence.from_result(action, first.model_copy(update={"outcome": "succeeded"}))
    with pytest.raises(ActionConflict):
        run(phone.invoke(action, gate=GATE))
    with pytest.raises(ActionConflict):
        phone.publish(action, report_for(other, confirmed_at=NOW))
    for delta in (-1, 1):
        with pytest.raises(ActionConflict):
            phone.publish(action, report_for(action, confirmed_at=NOW + timedelta(seconds=delta)))
    report = report_for(action, confirmed_at=NOW)
    phone.publish(action, report)
    assert CallEvidence.from_result(action, run(phone.recover(action))) == report
    assert phone.dial_count == 1
    run(phone.invoke(other, gate=GATE))
    with pytest.raises(ActionConflict):
        phone.publish(other, report_for(other, confirmed_at=NOW))  # 같은 제공자 보고 참조


@pytest.mark.parametrize(
    "answer, outcome",
    [
        ("declined", "failed"),
        ("alternatives", "partial"),
        ("needs_user", "partial"),
        ("unknown", "unknown"),
        ("answered", "succeeded"),
    ],
)
def test_final_report_and_tool_outcome_are_distinct(answer, outcome):
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    action = action_for()
    report = report_for(
        action,
        answer=answer,
        effect="unchanged",
        start=None,
        end=None,
        confirmed_at=None,
        alternatives=(SLOT.start,) if answer == "alternatives" else (),
    )
    phone.register(CALL, SUPPORT, report)
    result = run(phone.invoke(action, gate=GATE))
    assert result.execution_confirmed and result.outcome == outcome
    assert CallEvidence.from_result(action, result) == report


def test_only_valid_recovery_reads_consume_the_original_budget():
    phone = FakeBookingPhone(SCOPE, now=lambda: NOW, authorize=authorize)
    once = SUPPORT.recheck.model_copy(update={"max_attempts": 1})
    phone.register(CALL, SUPPORT.model_copy(update={"recheck": once}))
    action = action_for()
    first = run(phone.invoke(action, gate=GATE))
    phone.register(CALL, SUPPORT)  # 재등록으로 기존 통화의 조회 한도를 늘리지 않는다.
    with pytest.raises(ActionConflict):
        run(phone.recover(action.model_copy(update={"task_id": uuid4()})))
    assert run(phone.can_confirm(action, SLOT, **TARGET))
    assert run(phone.recover(action)) == first
    assert not run(phone.can_confirm(action, SLOT, **TARGET))
    with pytest.raises(BookingReadError, match="unavailable"):
        run(phone.recover(action))


@pytest.mark.parametrize(
    "during_check",
    ["denied", "unavailable", "reported", "expired", "stopped", "unsupported", "exhausted"],
)
def test_confirmation_rechecks_after_authorization(during_check):
    async def scenario():
        now, stopped = NOW, False
        first, checking, resume = Event(), Event(), Event()
        action = action_for()

        async def check(original):
            assert original == action
            if not first.is_set():
                first.set()
                return True
            checking.set()
            await resume.wait()
            if during_check == "unavailable":
                raise BookingReadError("unavailable")
            return during_check != "denied"

        phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=check)
        policy = SUPPORT.recheck.model_copy(update={"max_attempts": 1})
        phone.register(CALL, SUPPORT.model_copy(update={"recheck": policy}))
        await phone.invoke(action, gate=DispatchGate(send_before=DIAL, stopped=lambda: stopped))
        confirm = create_task(phone.can_confirm(action, SLOT, **TARGET))
        await wait_for(checking.wait(), timeout=1)
        if during_check == "reported":
            phone.publish(action, report_for(action, confirmed_at=now))
        elif during_check == "expired":
            now = CONFIRM
        elif during_check == "stopped":
            stopped = True
        elif during_check == "unsupported":
            phone.register(CALL, SUPPORT.model_copy(update={"status": "unsupported"}))
        elif during_check == "exhausted":
            await phone.recover(action)
        resume.set()
        assert not await confirm
        assert phone.dial_count == 1

    run(scenario())


@pytest.mark.parametrize("seconds, possible", [(1, False), (5, False), (6, True)])
def test_confirmation_needs_another_read_before_the_exclusive_deadline(seconds, possible):
    now = NOW
    phone = FakeBookingPhone(SCOPE, now=lambda: now, authorize=authorize)
    policy = SUPPORT.recheck.model_copy(
        update={
            "max_attempts": 2,
            "min_interval_seconds": 5,
            "available_until": NOW + timedelta(seconds=seconds),
        }
    )
    phone.register(CALL, SUPPORT.model_copy(update={"recheck": policy}))
    action = action_for()
    first = run(phone.invoke(action, gate=GATE))
    assert run(phone.can_confirm(action, SLOT, **TARGET))
    assert run(phone.recover(action)) == first
    assert run(phone.can_confirm(action, SLOT, **TARGET)) is possible
    now += timedelta(seconds=5)
    if possible:
        assert run(phone.recover(action)) == first
        assert not run(phone.can_confirm(action, SLOT, **TARGET))
    else:
        with pytest.raises(BookingReadError, match="unavailable"):
            run(phone.recover(action))
