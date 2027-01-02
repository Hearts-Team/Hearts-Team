"""계약 호출만 연결한다. 모델, DB, 실제 발신·푸시는 사용하지 않는다."""

import json
from asyncio import run
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app.contracts import (
    Action,
    BookingApprovalView,
    BookingDecision,
    BookingResult,
    CalendarEvent,
    PushNotification,
    Scope,
    TimeWindow,
    ToolResult,
    Verification,
)
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    CallEvidence,
    CallSupport,
    DialDestination,
    DisclosurePermission,
    ProposalEvidence,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
)
from app.contracts.interfaces import (
    ActionConflict,
    BookingPhone,
    BookingResources,
    DispatchGate,
    GuardedAction,
    NotificationHandoff,
    OperationStore,
    ProposalSupport,
)
from app.runtime.executor import ResourceActions
from mocks.booking_access import FakeCallAccess
from mocks.integration import FakeBookingResources
from mocks.interaction import FakeBookingPhone
from mocks.memory import FakeOperationStore
from mocks.proactivity import FakeNotificationHandoff, FakeProposalSupport

EXAMPLES = Path(__file__).parents[1] / "examples" / "notifications"
NOW = datetime.fromisoformat("2030-04-08T10:20:00+09:00")


class DentalExamples:
    """각 제공자의 입력과 시계를 독립적으로 변경할 수 있는 가상 자료."""

    def __init__(self):
        self.original = json.loads((EXAMPLES / "dental.json").read_text())
        raw = json.loads((EXAMPLES / "booking/dental-evidence.json").read_text())
        self.card = BookingApprovalView.model_validate_json(
            (EXAMPLES / "booking/dental-view.json").read_text()
        )
        self.decision = BookingDecision.model_validate(self.original["decision"])
        self.scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        self.proposal = ProposalEvidence.model_validate(raw["proposal_evidence"])
        self.account = AccountChoice.model_validate(raw["account"])
        self.selected = self.scope.model_copy(update={"account_id": self.account.account_id})
        self.candidate = TargetCandidate.model_validate(raw["candidate"])
        self.confirm = ApprovedCall.model_validate(raw["approved_call"])
        self.inquiry = ApprovedCall.model_validate(raw["inquiry_call"])
        self.report = CallEvidence.model_validate(raw["report"])
        self.inquiry_report = CallEvidence.model_validate(raw["inquiry_report"])
        self.clock = NOW
        self.proposals = FakeProposalSupport(now=self.now)
        self.proposals.add(self.scope, self.proposal)
        self.resources = FakeBookingResources(
            self.scope,
            accounts=[self.account],
            targets={self.proposal.source.resource_id: (self.candidate,)},
            now=self.now,
            valid_until=self.proposal.reference_until,
        )
        self.meeting = CalendarEvent(
            event_id=self.proposal.conflict.event_id,
            revision=self.proposal.conflict.revision,
            title="가상 팀 회의",
            window=self.candidate.event.window,
        )
        self.resources.events[self.account.account_id, self.meeting.event_id] = self.meeting
        self.access = FakeCallAccess(
            self.scope,
            self.resources,
            now=self.now,
            permissions=tuple(
                DisclosurePermission(owner=self.scope, **p) for p in raw["permissions"]
            ),
        )
        self.phone = FakeBookingPhone(self.scope, now=self.now, authorize=self.access)
        self.phone.register(self.confirm, CallSupport.model_validate(raw["support"]))
        self.phone.register(self.inquiry, CallSupport.model_validate(raw["inquiry_support"]))
        self.gate = DispatchGate(send_before=self.card.dial_before, stopped=lambda: False)
        # 원래 발신 ID와 수신처는 통화 결과나 발신 요청에서 역으로 가져오지 않는다.
        self.p = self.action(self.confirm, "00000000-0000-4000-8000-000000000201")
        self.inquiry_p = self.action(self.inquiry, "00000000-0000-4000-8000-000000000203")

    def now(self):
        return self.clock

    def action(self, call, operation_id):
        return Action(
            operation_id=operation_id,
            task_id=uuid4(),
            scope=self.scope,
            tool_name="booking_call",
            arguments=call.model_dump(mode="json"),
        )

    def bind(self, action, decision, *, previous_report=None):
        if not self.access.bind(
            action,
            self.card,
            decision,
            resource_id=self.proposal.source.resource_id,
            target=self.candidate,
            previous_report=previous_report,
        ):
            return False
        self.resources.calls[action.operation_id] = (
            self.scope,
            DialDestination(
                branch_ref="branch-1", contact_ref="contact-v1", phone_number="virtual-only"
            ),
        )
        return True


def test_dental_contracts_share_the_original_target_and_report():
    scene = DentalExamples()
    scope, selected = scene.scope, scene.selected
    card, proposal, p = scene.card, scene.proposal, scene.p
    source: ProposalSupport = scene.proposals
    calendar: BookingResources = scene.resources
    calls: BookingPhone = scene.phone
    outbox: NotificationHandoff = FakeNotificationHandoff(
        now=scene.now, lookup_until=proposal.reference_until
    )
    store: OperationStore = FakeOperationStore()
    q = proposal.proposal.proposal_id
    current = run(source.inspect(scope, q))
    assert current.can_start(scene.now())
    assert run(source.hold(scope, q, proposal.problem_ref, "accepted")) == "held"
    assert run(calendar.list_accounts(scope)) == [scene.account]
    target = run(
        calendar.inspect_target(selected, TargetQuery(resource_id=proposal.source.resource_id))
    ).candidates[0]
    assert target.event.event_id != scene.meeting.event_id
    assert target.refs.account_id == selected.account_id == proposal.conflict.account_id
    assert target.event.window.start == proposal.source.facts.starts_at
    assert target.calendar_support.can_update(scene.now())
    assert {"start", "end"} <= set(scene.account.writable_fields) & set(target.writable_fields)
    busy = run(scene.resources.list_events(selected, target.event.window))
    assert scene.meeting in busy.events and target.event in busy.events
    for period in card.approval.allowed_windows:
        assert not run(scene.resources.list_events(selected, period)).events

    choices = (scene.inquiry, scene.confirm)
    assert tuple(c.requirements.mode for c in choices) == card.allowed_options
    for call in choices:
        req = call.requirements
        assert call.matches_view(card) and target.matches_call(req) and scene.access.permits(call)
        assert run(calls.assess(scope, req)).allows(req, scene.now())
    assert scene.phone.dial_count == scene.resources.update_calls == 0
    assert not scene.resources.calls
    approval_push, result_push = map(PushNotification.model_validate, scene.original["pushes"][1:])
    receipt = run(outbox.submit(scope, approval_push, result_version=None))
    assert receipt.status == "accepted" and receipt.key.reference_id == card.approval.approval_id
    assert scene.bind(p, scene.decision)
    entered = scene.now()
    pending = run(calls.invoke(p, gate=scene.gate))
    assert CallEvidence.from_result(p, pending).report == "pending"

    # 상대가 제시한 시간과 이후 모델의 요청은 보고에서 복사하지 않는다.
    offered = TimeWindow(start="2030-04-12T11:00:00+09:00", end="2030-04-12T11:30:00+09:00")
    scene.clock = datetime.fromisoformat("2030-04-08T10:30:59+09:00")
    assert run(
        scene.phone.can_confirm(
            p, offered, branch_ref="branch-1", service_ref="visit-type-1", target_ref="visit-1"
        )
    )
    scene.clock = datetime.fromisoformat("2030-04-08T10:32:00+09:00")
    scene.phone.publish(p, scene.report)
    confirmed = CallEvidence.from_result(p, run(calls.recover(p)))
    interval = confirmed.confirmed_window(p, entered_at=entered, observed_at=scene.now())
    assert interval == offered
    assert scene.resources.update_calls == 0
    assert "report_ref" not in confirmed.for_model()
    assert card.approval.calendar_effect == "update"
    assert target.event.revision == "r7"
    c = Action(
        operation_id=uuid4(),
        task_id=p.task_id,
        scope=selected,
        tool_name="update_calendar_event",
        expected_revision=target.event.revision,
        arguments={"event_id": "dental-3", "changes": offered.model_dump(mode="json")},
    )
    assert target.matches_update(c.arguments, interval)
    assert c.operation_id != p.operation_id and run(store.lookup(c)) is None
    approved_target = target.refs.target_ref
    assert approved_target is not None
    changes: GuardedAction[TargetQuery, TargetInspection] = ResourceActions(
        reader=calendar,
        writer=calendar,
        verifier=scene.resources,
        store=store,
        target_ref=lambda _: approved_target,
    )
    write = DispatchGate(send_before=card.calendar_before, stopped=lambda: False)
    summary = run(changes.invoke(c, gate=write))
    assert summary.outcome == "succeeded" and summary.data == {"target_matches": True}
    check = run(store.lookup(c))
    assert isinstance(check, Verification) and check.verdict == "applied"
    assert run(changes.recover(c)) == summary and scene.resources.verify_calls == 1
    assert TimeWindow.model_validate({k: check.evidence[k] for k in ("start", "end")}) == interval
    assert scene.resources.events[selected.account_id, scene.meeting.event_id] == scene.meeting
    assert scene.phone.dial_count == scene.resources.update_calls == 1
    expected = BookingResult.model_validate(scene.original["result"])
    assert (expected.confirmed_start, expected.confirmed_end) == (interval.start, interval.end)
    assert (expected.outcome, expected.calendar) == ("CONFIRMED", "updated")
    run(scene.proposals.resolve(scope, q))
    assert run(source.inspect(scope, q)).state == "resolved"
    result = run(outbox.submit(scope, result_push, result_version=1))
    assert result.status == "accepted" and result.key.reference_id == card.approval.run_id
    assert run(outbox.lookup(scope, result.key)) == result
    assert set(result_push.model_dump()) == {"kind", "reference_id", "expires_at"}


@pytest.mark.parametrize("case", ["no_request", "other_time", "other_event", "extra_field"])
def test_valid_report_alone_does_not_request_a_calendar_change(case):
    scene = DentalExamples()
    p = scene.p
    assert scene.bind(p, scene.decision)
    run(scene.phone.invoke(p, gate=scene.gate))
    scene.clock = scene.card.confirm_before + timedelta(minutes=1)
    scene.phone.publish(p, scene.report)
    fact = CallEvidence.from_result(p, run(scene.phone.recover(p)))
    interval = fact.confirmed_window(p, entered_at=NOW, observed_at=scene.now())
    assert interval is not None
    request = (
        None
        if case == "no_request"
        else {
            "event_id": "meeting-7" if case == "other_event" else "dental-3",
            "changes": {
                "start": "2030-04-12T10:00:00+09:00"
                if case == "other_time"
                else "2030-04-12T11:00:00+09:00",
                "end": "2030-04-12T11:30:00+09:00",
            },
        }
    )
    if case == "extra_field":
        request["changes"]["title"] = "다른 일정"
    assert not scene.candidate.matches_update(request, interval)
    assert scene.resources.update_calls == 0
    assert scene.phone.dial_count == 1


@pytest.mark.parametrize("choice", ["reject", "inquiry", "expired", "other_card", "missing_option"])
def test_confirm_request_is_not_authorized_by_other_decisions(choice):
    scene = DentalExamples()
    decision = scene.decision
    if choice == "reject":
        decision = BookingDecision(approval_id=decision.approval_id, approve=False)
        assert scene.card.accepts(decision)  # 유효한 응답이어도 실행 권한은 없다.
        assert not scene.bind(scene.inquiry_p, decision)
    elif choice == "inquiry":
        decision = decision.model_copy(update={"option_id": "inquire_only"})
    elif choice == "expired":
        scene.clock = scene.card.approval.expires_at
    elif choice == "other_card":
        decision = decision.model_copy(update={"approval_id": uuid4()})
    else:
        scene.card = BookingApprovalView.model_validate(
            scene.card.model_dump()
            | {
                "allowed_options": ["inquire_only"],
                "confirm_before": None,
                "calendar_before": None,
                "approval": scene.card.approval.model_dump()
                | {
                    "disclosure_fields": [],
                    "calendar_effect": "none",
                    "objective": "가능한 시간만 묻습니다.",
                },
            }
        )
    assert not scene.bind(scene.p, decision)
    assert not scene.resources.calls
    blocked = run(scene.phone.invoke(scene.p, gate=scene.gate))
    assert CallEvidence.from_result(scene.p, blocked).dispatch == "not_sent"
    assert scene.phone.dial_count == scene.resources.update_calls == 0


def test_inquiry_uses_its_own_call_without_identity_confirmation_or_calendar():
    scene = DentalExamples()
    scene.access.permissions.clear()
    decision = BookingDecision(
        approval_id=scene.card.approval.approval_id, approve=True, option_id="inquire_only"
    )
    p = scene.inquiry_p
    assert scene.bind(p, decision)
    assert not scene.bind(scene.p, scene.decision)  # 같은 A로 두 P를 묶지 않는다.
    assert not p.arguments["disclosures"] and not p.arguments["requirements"].get("target_ref")
    result = run(scene.phone.invoke(p, gate=scene.gate))
    assert result.execution_confirmed
    assert not run(
        scene.phone.can_confirm(
            p,
            scene.card.approval.allowed_windows[0],
            branch_ref="branch-1",
            service_ref="visit-type-1",
            target_ref=None,
        )
    )
    scene.phone.publish(p, scene.inquiry_report)
    report = CallEvidence.from_result(p, run(scene.phone.recover(p)))
    assert report.answer == "answered" and report.alternatives
    assert report.confirmed_window(p, entered_at=NOW, observed_at=scene.now()) is None
    assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0


def test_outside_alternative_requires_unchanged_original_and_fresh_decision():
    scene = DentalExamples()
    first = scene.p
    assert scene.bind(first, scene.decision)
    run(scene.phone.invoke(first, gate=scene.gate))
    later = TimeWindow(start="2030-04-12T14:00:00+09:00", end="2030-04-12T14:30:00+09:00")
    alternative = CallEvidence.model_validate(
        scene.report.model_dump()
        | dict(
            answer="alternatives",
            effect="unchanged",
            alternatives=[later.start],
            confirmed_at=None,
            start=None,
            end=None,
        )
    )
    scene.phone.publish(first, alternative)
    result = run(scene.phone.recover(first))
    assert result.outcome == "partial"
    evidence = CallEvidence.from_result(first, result)
    new_call = ApprovedCall.model_validate(
        scene.confirm.model_dump()
        | {"requirements": scene.confirm.requirements.model_dump() | {"windows": [later]}}
    )
    support = run(scene.phone.assess(scene.scope, scene.confirm.requirements))
    scene.phone.register(new_call, support)
    assert run(scene.phone.assess(scene.scope, new_call.requirements)).allows(
        new_call.requirements, NOW
    )
    second = first.model_copy(
        update={"operation_id": uuid4(), "arguments": new_call.model_dump(mode="json")}
    )
    new_id = uuid4()
    scene.card = BookingApprovalView.model_validate(
        scene.card.model_dump()
        | {
            "reason": "alternative",
            "view_version": 4,
            "allowed_options": ["confirm_within_limits"],
            "approval": scene.card.approval.model_dump()
            | {
                "approval_id": new_id,
                "allowed_windows": [later],
                "objective": "오후 2시로 바로 확정하기 위해 다시 전화하고 변경되면 일정도 옮깁니다.",
            },
        }
    )
    decision = BookingDecision(approval_id=new_id, approve=True, option_id="confirm_within_limits")
    assert not scene.bind(second, scene.decision, previous_report=evidence)
    assert not scene.bind(second, decision)
    for invalid in (
        {"effect": "unknown"},
        {"operation_id": uuid4()},
        {"alternatives": [scene.report.start]},
    ):
        assert not scene.bind(second, decision, previous_report=evidence.model_copy(update=invalid))
    assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
    assert scene.bind(second, decision, previous_report=evidence)
    assert run(scene.phone.invoke(second, gate=scene.gate)).execution_confirmed
    with pytest.raises(ActionConflict):
        run(scene.phone.invoke(second, gate=scene.gate))
    assert scene.phone.dial_count == 2 and scene.resources.update_calls == 0


def test_booking_a_new_visit_is_not_a_reschedule():
    scene = DentalExamples()
    req = scene.confirm.requirements.model_dump() | {"purpose": "book", "target_ref": None}
    new_visit = ApprovedCall.model_validate(scene.confirm.model_dump() | {"requirements": req})
    assert not new_visit.matches_choice(scene.card, scene.decision, decided_at=NOW)
    assert not scene.candidate.matches_call(new_visit.requirements)


def test_untrusted_or_conflicting_disclosure_sources_fail_closed():
    scene = DentalExamples()
    (proof,) = scene.access.permissions.values()
    with pytest.raises(ValueError):
        DisclosurePermission.model_validate(proof.model_dump() | {"source": "model"})
    with pytest.raises(ValueError):
        FakeCallAccess(
            scene.scope,
            scene.resources,
            now=scene.now,
            permissions=(proof.model_copy(update={"permitted": False}), proof),
        )


def test_revoke_after_dial_closes_confirmation():
    scene = DentalExamples()
    assert scene.bind(scene.p, scene.decision)
    result = run(scene.phone.invoke(scene.p, gate=scene.gate))
    assert result.execution_confirmed
    scene.access.permissions.clear()
    assert not run(
        scene.phone.can_confirm(
            scene.p,
            TimeWindow(start=scene.report.start, end=scene.report.end),
            branch_ref="branch-1",
            service_ref="visit-type-1",
            target_ref="visit-1",
        )
    )
    assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0


@pytest.mark.parametrize(
    "field",
    [
        "owner",
        "about_user",
        "branch_ref",
        "service_ref",
        "contact_ref",
        "purpose",
        "permitted",
        "valid_until",
        "disclosure",
    ],
)
def test_required_disclosure_is_checked_independently_before_approval_and_dial(field):
    scene = DentalExamples()
    assert scene.access.permits(scene.confirm)
    assert scene.bind(scene.p, scene.decision)
    ref = scene.confirm.disclosures[0]
    proof = scene.access.permissions[ref]
    replacement = {
        "owner": scene.scope.model_copy(update={"user_id": uuid4()}),
        "about_user": False,
        "branch_ref": "other",
        "service_ref": "other",
        "contact_ref": "old",
        "purpose": "book",
        "permitted": False,
        "valid_until": NOW,
        "disclosure": ref.model_copy(update={"value_ref": "another"}),
    }[field]
    scene.access.permissions[ref] = DisclosurePermission.model_validate(
        proof.model_dump() | {field: replacement}
    )
    assert not scene.access.permits(scene.confirm)
    denied = run(scene.phone.invoke(scene.p, gate=scene.gate))
    assert CallEvidence.from_result(scene.p, denied).reason == "denied"
    assert scene.phone.dial_count == scene.resources.update_calls == 0


@pytest.mark.parametrize("change", ["missing_contact", "old_contact", "changed_target", "expired"])
def test_bound_call_rechecks_live_destination_and_evidence(change):
    scene = DentalExamples()
    assert scene.bind(scene.p, scene.decision)
    original = scene.candidate
    if change == "missing_contact":
        scene.resources.calls.clear()
    elif change == "expired":
        scene.resources.valid_until = NOW
    else:
        scene.resources.targets["old-notice"] = (original,)
        field = "contact_ref" if change == "old_contact" else "target_ref"
        altered = original.refs.model_copy(update={field: "new"})
        scene.resources.targets[scene.proposal.source.resource_id] = (
            original.model_copy(update={"refs": altered}),
        )
    result = run(scene.phone.invoke(scene.p, gate=scene.gate))
    assert CallEvidence.from_result(scene.p, result).dispatch == "not_sent"
    assert scene.phone.dial_count == scene.resources.update_calls == 0


@pytest.mark.parametrize(
    "field", ["windows", "disclosure_fields", "duration_minutes", "confirm_before"]
)
def test_displayed_limits_cannot_be_widened_by_phone_request(field):
    scene = DentalExamples()
    req = scene.confirm.requirements
    changed = {
        "windows": req.windows[:1],
        "disclosure_fields": [],
        "duration_minutes": 20,
        "confirm_before": req.confirm_before + timedelta(minutes=1),
    }[field]
    changes = {"requirements": req.model_dump() | {field: changed}}
    if field == "disclosure_fields":
        changes["disclosures"] = []
    call = ApprovedCall.model_validate(scene.confirm.model_dump() | changes)
    assert not call.matches_choice(scene.card, scene.decision, decided_at=NOW)


@pytest.mark.parametrize(
    "change",
    [
        "before_dial",
        "future",
        "deadline",
        "late",
        "no_proof",
        "different",
        "wrong_effect",
        "other_p",
        "out_of_window",
        "wrong_duration",
        "inquiry_violation",
    ],
)
def test_reported_facts_do_not_imply_a_valid_followup_interval(change):
    scene = DentalExamples()
    action = scene.inquiry_p if change == "inquiry_violation" else scene.p
    report = scene.report
    observed = scene.card.confirm_before + timedelta(minutes=1)
    delta = timedelta(seconds=1)
    changes = {
        "before_dial": {"confirmed_at": NOW - delta},
        "future": {"confirmed_at": report.confirmed_at},
        "deadline": {"confirmed_at": scene.card.confirm_before},
        "late": {"confirmed_at": scene.card.confirm_before + delta},
        "no_proof": {"confirmed_at": None},
        "different": {"target_match": "different"},
        "wrong_effect": {"effect": "booked"},
        "other_p": {"operation_id": uuid4()},
        "out_of_window": {
            "start": report.start + timedelta(hours=1),
            "end": report.end + timedelta(hours=1),
        },
        "wrong_duration": {"end": report.end + delta},
        "inquiry_violation": {"operation_id": action.operation_id},
    }[change]
    if change == "future":
        observed = NOW
    fact = CallEvidence.model_validate(report.model_dump() | changes)
    assert fact.confirmed_window(action, entered_at=NOW, observed_at=observed) is None
    assert fact.for_model()["effect"] == fact.effect


def test_only_approved_length_can_complete_a_missing_end_and_proof_is_private():
    scene = DentalExamples()
    report = scene.report
    proof = dict(
        operation_id=scene.p.operation_id,
        report_ref=report.report_ref,
        report_version=report.report_version,
        evidence_ref="private-proof",
        confirm_before=scene.card.confirm_before,
    )
    final = CallEvidence.model_validate(
        report.model_dump() | dict(end=None, confirmed_at=None, proof=proof)
    )
    slot = final.confirmed_window(scene.p, entered_at=NOW, observed_at=scene.card.calendar_before)
    assert slot.end == report.end
    assert not {"operation_id", "proof", "report_ref", "report_version"} & final.for_model().keys()


@pytest.fixture
def change():
    return Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4()),
        tool_name="update_calendar_event",
        arguments={"event_id": "dental", "changes": {"start": "11:00", "end": "11:30"}},
        expected_revision="r7",
    )


@pytest.mark.parametrize("observation", ["unknown", "not_applied"])
@pytest.mark.parametrize("first", ["result", "verification"])
def test_first_owner_preserves_success_in_both_orders(change, observation, first):
    store = FakeOperationStore()
    owner = run(store.try_claim(change))
    result = ToolResult(operation_id=change.operation_id, outcome="succeeded")
    check = Verification(operation_id=change.operation_id, verdict=observation, checked_at=NOW)
    if first == "verification":
        run(store.record_verification(change, check))
        assert run(store.lookup(change)) == check
        run(store.record_result(owner, result))
    else:
        run(store.record_result(owner, result))
        with pytest.raises(ActionConflict):
            run(store.record_verification(change, check))
    assert run(store.lookup(change)) == result
    assert run(store.try_claim(change)) == result
    with pytest.raises(ActionConflict):
        run(store.record_result(owner, result))


@pytest.mark.parametrize("outcome", ["unknown", "failed"])
def test_result_is_consumed_even_if_last_observation_changes(change, outcome):
    store = FakeOperationStore()
    owner = run(store.try_claim(change))
    result = ToolResult(operation_id=change.operation_id, outcome=outcome)
    run(store.record_result(owner, result))
    check = Verification(operation_id=change.operation_id, verdict="unknown", checked_at=NOW)
    if outcome == "unknown":
        run(store.record_verification(change, check))
    else:
        with pytest.raises(ActionConflict):
            run(store.record_verification(change, check))
    with pytest.raises(ActionConflict):
        run(store.record_result(owner, result.model_copy(update={"outcome": "succeeded"})))
    assert run(store.lookup(change)) == (check if outcome == "unknown" else result)


def test_action_comparison_keeps_json_types(change):
    store = FakeOperationStore()
    change.arguments["changes"]["flag"] = True
    run(store.try_claim(change))
    change.arguments["changes"]["flag"] = 1
    with pytest.raises(ActionConflict):
        run(store.lookup(change))


def test_applied_cannot_be_overwritten_and_only_the_original_action_can_be_read(change):
    store = FakeOperationStore()
    owner = run(store.try_claim(change))
    original = change.model_copy(deep=True)
    applied = Verification(operation_id=change.operation_id, verdict="applied", checked_at=NOW)
    run(store.record_verification(change, applied))
    with pytest.raises(ActionConflict):
        run(
            store.record_result(
                owner, ToolResult(operation_id=change.operation_id, outcome="failed")
            )
        )
    change.arguments["changes"]["end"] = "12:00"
    with pytest.raises(ActionConflict):
        run(store.lookup(change))
    with pytest.raises(ActionConflict):
        run(store.lookup(original.model_copy(update={"expected_revision": "r8"})))
    assert run(store.lookup(original)) == applied
