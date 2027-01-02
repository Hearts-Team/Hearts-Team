"""계정별로 격리된 가상 원본에서 예약 조회와 조건부 전송 경계를 확인한다."""

from asyncio import Event, create_task, run, wait_for
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Action, CalendarEvent, Scope, TimeWindow, ToolResult, Verdict
from app.contracts.booking import (
    AccountChoice,
    BookingReadError,
    CalendarDispatch,
    CalendarSupport,
    DialDestination,
    DurationEvidence,
    RecheckPolicy,
    TargetCandidate,
    TargetInspection,
    TargetQuery,
    TargetRefs,
)
from app.contracts.interfaces import ActionConflict, DispatchGate, GuardedAction
from app.runtime.executor import ResourceActions
from mocks.integration import FakeBookingResources
from mocks.memory import FakeOperationStore

NOW = datetime(2030, 4, 8, 1, 30, tzinfo=UTC)
LIMIT = NOW + timedelta(minutes=10)
GATE = DispatchGate(send_before=LIMIT, stopped=lambda: False)
FIELDS = ("start", "end")
TARGET = "stable"


@pytest.fixture
def booking():
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    account = AccountChoice(account_id=uuid4(), label="시험 계정", writable_fields=FIELDS)
    scope = owner.model_copy(update={"account_id": account.account_id})
    event = CalendarEvent(
        event_id="dental",
        revision="r7",
        title="가상치과",
        window=TimeWindow(start="2030-04-09T15:00:00+09:00", end="2030-04-09T15:30:00+09:00"),
    )
    candidate = TargetCandidate(
        refs=TargetRefs(
            branch_ref="branch",
            contact_ref="v1",
            service_ref="visit",
            target_ref=TARGET,
            account_id=scope.account_id,
            event_id=event.event_id,
        ),
        destination="가상치과",
        relation="first",
        event=event,
        writable_fields=FIELDS,
        calendar_support=CalendarSupport(
            conditional_revision=True,
            stop_before_send=True,
            verify_interval=True,
            recheck=RecheckPolicy(available_until=LIMIT, min_interval_seconds=1, max_attempts=3),
        ),
    )
    resources = FakeBookingResources(
        owner, accounts=[account], targets={"sms": (candidate,)}, now=lambda: NOW, valid_until=LIMIT
    )
    action = Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        tool_name="update_calendar_event",
        scope=scope,
        expected_revision=event.revision,
        arguments={
            "event_id": event.event_id,
            "changes": {"start": "2030-04-12T11:00:00+09:00", "end": "2030-04-12T11:30:00+09:00"},
        },
    )
    return resources, candidate, action


def test_account_scope_and_complete_calendar(booking):
    fake, target, action = booking
    scope = action.scope
    second = AccountChoice(account_id=uuid4(), label="공유", writable_fields=())
    fake.accounts[second.account_id] = second
    assert len(run(fake.list_accounts(fake.scope))) == 2
    assert run(fake.list_accounts(scope)) == [fake.accounts[scope.account_id]]
    for field in ("user_id", "assistant_id", "account_id"):
        with pytest.raises(BookingReadError, match="not_found"):
            run(fake.list_accounts(scope.model_copy(update={field: uuid4()})))
    period = target.event.window
    fake.events[second.account_id, "dental"] = target.event
    fake.events[scope.account_id, "meeting"] = target.event.model_copy(
        update={"event_id": "meeting"}
    )
    assert len(run(fake.list_events(scope, period)).events) == 2
    adjacent = TimeWindow(start=period.end, end=period.end + timedelta(hours=1))
    assert run(fake.list_events(scope, adjacent)).events == ()
    fake.incomplete = True
    with pytest.raises(BookingReadError, match="incomplete"):
        run(fake.list_events(scope, period))
    fake.offline = True
    with pytest.raises(BookingReadError, match="unavailable"):
        run(fake.list_accounts(fake.scope))
    fake.offline = False
    fake.revoked.update(fake.accounts)
    assert run(fake.list_accounts(fake.scope)) == []
    with pytest.raises(BookingReadError, match="revoked"):
        run(fake.verify(action))


def test_target_identity_and_contact_binding(booking):
    fake, target, action = booking
    previous = target.refs.model_copy(
        update={"booking_ref": "clinic-id", "account_id": None, "event_id": None}
    )
    query = TargetQuery(resource_id="sms", previous=previous)
    result = run(fake.inspect_target(action.scope, query))
    assert result.candidates[0].relation == "same"
    assert TargetInspection.model_validate_json(result.model_dump_json()) == result
    unknown = TargetQuery(
        resource_id="sms", previous=previous.model_copy(update={"target_ref": None})
    )
    assert run(fake.inspect_target(action.scope, unknown)).candidates[0].relation == "unknown"
    meeting = query.model_copy(update={"candidate_event_id": "meeting"})
    assert run(fake.inspect_target(action.scope, meeting)).status == "missing"
    phone = DialDestination(branch_ref="branch", contact_ref="v1", phone_number="virtual-only")
    assert phone.phone_number not in repr(phone) + phone.model_dump_json()
    operation = uuid4()
    fake.calls[operation] = fake.scope, phone
    assert run(fake.resolve_contact(fake.scope, "branch", "v1", operation)) == phone
    fake.revoked.add(action.scope.account_id)
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.resolve_contact(fake.scope, "branch", "v1", operation))
    fake.revoked.clear()
    for branch, call in [("other", operation), ("branch", uuid4())]:
        with pytest.raises(BookingReadError, match="not_found"):
            run(fake.resolve_contact(fake.scope, branch, "v1", call))
    changed = target.refs.model_copy(update={"contact_ref": "v2", "target_ref": "another"})
    other = target.model_copy(update={"refs": changed})
    fake.targets["sms"] = (target, other)
    choices = run(fake.inspect_target(action.scope, query))
    assert choices.status == "multiple"
    assert [c.relation for c in choices.candidates] == ["same", "different"]
    fake.targets["sms"] = (other,)
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.resolve_contact(fake.scope, "branch", "v1", operation))
    fake.targets["sms"] = None
    assert run(fake.inspect_target(action.scope, query)).status == "unverified"


def test_live_contact_conflict_blocks_old_and_new_destinations(booking):
    fake, target, action = booking
    p1, p2 = uuid4(), uuid4()
    old = DialDestination(branch_ref="branch", contact_ref="v1", phone_number="virtual-old")
    new = DialDestination(branch_ref="branch", contact_ref="v2", phone_number="virtual-new")
    fake.calls[p1] = fake.scope, old
    fake.calls[p2] = fake.scope, new
    fake.targets["earlier"] = (target,)
    refs = target.refs.model_copy(update={"contact_ref": "v2"})
    fake.targets["sms"] = (target.model_copy(update={"refs": refs}),)
    for operation, contact in ((p1, old), (p2, new)):
        with pytest.raises(BookingReadError, match="not_found"):
            run(fake.resolve_contact(fake.scope, "branch", contact.contact_ref, operation))
    del fake.targets["earlier"]
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.resolve_contact(fake.scope, "branch", "v2", p1))
    assert run(fake.resolve_contact(fake.scope, "branch", "v2", p2)) == new
    for scope in (action.scope, fake.scope.model_copy(update={"assistant_id": uuid4()})):
        with pytest.raises(BookingReadError, match="not_found"):
            run(fake.resolve_contact(scope, "branch", "v2", p2))
    fake.now = lambda: LIMIT
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.resolve_contact(fake.scope, "branch", "v2", p2))


def test_invalid_evidence_and_dispatch_combinations(booking):
    _, target, action = booking
    with pytest.raises(ValidationError):
        TargetRefs.model_validate(target.refs.model_dump(exclude={"account_id"}))
    data = target.model_dump()
    data["event"]["event_id"] = "meeting"
    with pytest.raises(ValidationError):
        TargetCandidate.model_validate(data)
    with pytest.raises(ValidationError):
        DurationEvidence(minutes=30, source="calendar", applies_to_new_slot=True, source_ref="r7")
    with pytest.raises(ValidationError):
        TargetInspection(status="unique", candidates=(), checked_at=NOW, valid_until=LIMIT)
    for dispatch in ("not_sent", "unknown"):
        with pytest.raises(ValidationError):
            CalendarDispatch(
                dispatch=dispatch,
                result=ToolResult(operation_id=action.operation_id, outcome="succeeded"),
            )


def test_calendar_dispatch_excludes_event_and_error_before_recording(booking):
    _, _, action = booking
    raw = ToolResult(
        operation_id=action.operation_id,
        outcome="failed",
        data={"event": "synthetic-event"},
        error="synthetic-error",
    )
    dispatch = CalendarDispatch(dispatch="not_sent", reason="denied", result=raw)
    raw.outcome = "succeeded"
    assert "synthetic" not in dispatch.model_dump_json()
    assert CalendarDispatch.model_validate_json(dispatch.model_dump_json()) == dispatch
    assert dispatch.for_record(action) == ToolResult(
        operation_id=action.operation_id, outcome="failed"
    )
    with pytest.raises(ValidationError):
        dispatch.result.outcome = "succeeded"
    with pytest.raises(ValueError):
        dispatch.for_record(action.model_copy(update={"operation_id": uuid4()}))


@pytest.mark.parametrize(
    "case,reason",
    [
        ("stopped", "stopped"),
        ("expired", "expired"),
        ("revoked", "denied"),
        ("field", "denied"),
        ("account", "denied"),
        ("swap", "target_changed"),
        ("modified", "target_changed"),
        ("budget", "unsupported"),
    ],
)
def test_change_blocked_before_transport(booking, case, reason):
    fake, target, action = booking
    stopped = False

    async def wait_for_permission():
        nonlocal stopped
        if case == "stopped":
            stopped = True
        elif case == "expired":
            fake.now = lambda: LIMIT
        elif case == "revoked":
            fake.revoked.add(action.scope.account_id)
        elif case == "field":
            fake.targets["sms"] = (target.model_copy(update={"writable_fields": ("start",)}),)
        elif case == "account":
            key = action.scope.account_id
            fake.accounts[key] = fake.accounts[key].model_copy(update={"writable_fields": ()})
        elif case == "swap":
            changed = target.refs.model_copy(update={"target_ref": "other-visit"})
            fake.targets["sms"] = (target.model_copy(update={"refs": changed}),)
        elif case == "modified":
            action.arguments["changes"]["end"] = "2030-04-12T12:00:00+09:00"
        else:
            support = target.calendar_support.model_dump()
            support["recheck"]["max_attempts"] = 0
            restricted = CalendarSupport.model_validate(support)
            fake.targets["sms"] = (target.model_copy(update={"calendar_support": restricted}),)

    fake.before_send = wait_for_permission
    gate = DispatchGate(send_before=LIMIT, stopped=lambda: stopped)
    blocked = run(fake.update_guarded(action, expected_target_ref=TARGET, gate=gate))
    assert blocked.dispatch == "not_sent" and blocked.result.outcome == "failed"
    assert blocked.reason == reason
    assert blocked.result.operation_id == action.operation_id
    assert fake.update_calls == 0


def test_swapped_target_before_update_preserves_the_original_calendar(booking):
    fake, target, action = booking
    changed = target.refs.model_copy(update={"target_ref": "other-visit"})
    fake.targets["sms"] = (target.model_copy(update={"refs": changed}),)
    blocked = run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    assert (blocked.dispatch, blocked.reason) == ("not_sent", "target_changed")
    assert fake.events[action.scope.account_id, "dental"] == target.event
    assert fake.update_calls == 0


@pytest.mark.parametrize("lost", [False, True])
def test_read_back_both_times_without_retransmission(booking, lost):
    fake, target, action = booking
    fake.lose_response = lost
    dispatched = run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    assert dispatched.dispatch == "sent"
    assert dispatched.result.outcome == ("unknown" if lost else "succeeded")
    key = (action.scope.account_id, "dental")
    updated = fake.events[key]
    # 원본 조회가 늦게 따라오는 동안 아직 과거 일정만 보이는 상황이다.
    fake.events[key] = target.event
    assert run(fake.verify(action)).verdict == Verdict.NOT_APPLIED
    fake.now = lambda: NOW + timedelta(seconds=1)
    fake.incomplete = True
    assert run(fake.verify(action)).verdict == Verdict.UNKNOWN
    fake.now = lambda: NOW + timedelta(seconds=2)
    fake.incomplete = False
    fake.events[key] = updated
    check = run(fake.verify(action))
    assert check.verdict == Verdict.APPLIED and check.evidence["marked"] is True
    assert check.evidence["end"] == "2030-04-12T02:30:00+00:00"
    query = TargetQuery(resource_id="sms", previous=target.refs)
    fresh = run(fake.inspect_target(action.scope, query)).candidates[0]
    assert fresh.event == updated and fresh.relation == "same"
    assert fresh.event.revision != action.expected_revision
    assert fake.update_calls == 1 and fake.verify_calls == 3


@pytest.mark.parametrize("lost", [True, False])
def test_guarded_resource_adapter_verifies_the_booking_action_before_success(booking, lost):
    fake, target, action = booking
    fake.lose_response = lost
    store = FakeOperationStore()
    actions: GuardedAction[TargetQuery, TargetInspection] = ResourceActions(
        reader=fake,
        writer=fake,
        verifier=fake,
        store=store,
        target_ref=lambda _: target.refs.target_ref,
    )
    query = TargetQuery(resource_id="sms", previous=target.refs)
    observed = run(actions.assess(action.scope, query))
    assert observed.candidates[0].refs == target.refs
    assert fake.update_calls == 0 and run(store.lookup(action)) is None
    result = run(actions.invoke(action, gate=GATE))
    assert result.outcome == "succeeded" and result.data == {"target_matches": True}
    check = run(store.lookup(action))
    assert check.verdict == Verdict.APPLIED
    assert TimeWindow.model_validate(
        {name: check.evidence[name] for name in FIELDS}
    ) == TimeWindow.model_validate(action.arguments["changes"])
    assert run(actions.recover(action)) == run(actions.invoke(action, gate=GATE)) == result
    assert fake.update_calls == fake.verify_calls == 1


def test_lost_response_cannot_claim_an_external_edit_to_the_same_interval(booking):
    fake, target, action = booking
    key = action.scope.account_id, "dental"
    window = TimeWindow.model_validate(action.arguments["changes"])
    other = target.event.model_copy(update={"revision": "r8", "window": window})
    fake.events[key] = other
    fake.lose_response = True
    store = FakeOperationStore()
    actions = ResourceActions(
        reader=fake, writer=fake, verifier=fake, store=store, target_ref=lambda _: TARGET
    )

    # 버전 충돌 응답을 잃어도 시각만으로 우리 작업의 성공을 확정하지 않는다.
    result = run(actions.invoke(action, gate=GATE))
    assert result.outcome == "unknown" and not result.data
    check = run(store.lookup(action))
    assert check.verdict == Verdict.UNKNOWN and check.evidence["marked"] is False
    fake.now = lambda: NOW + timedelta(seconds=1)
    assert run(actions.recover(action)) == result
    assert fake.events[key] == other and fake.update_calls == 1 and fake.verify_calls == 2


def test_only_the_marked_operation_with_both_approved_times_is_applied(booking):
    fake, _, action = booking
    key = action.scope.account_id, "dental"
    run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    updated = fake.events[key]

    # 같은 시각을 요청한 다른 작업은 기존 표식을 가져가거나 덮어쓸 수 없다.
    other = action.model_copy(update={"operation_id": uuid4()})
    rejected = run(fake.update_guarded(other, expected_target_ref=TARGET, gate=GATE))
    assert rejected.result.outcome == "failed"
    check = run(fake.verify(other))
    assert check.verdict == Verdict.UNKNOWN and check.evidence["marked"] is False
    assert run(fake.verify(action)).verdict == Verdict.APPLIED

    # 표식이 그대로 남아도 시작 또는 종료가 달라진 원본은 성공 근거가 아니다.
    for second, field in enumerate(FIELDS, start=1):
        now = NOW + timedelta(seconds=second)
        fake.now = lambda: now
        moved = getattr(updated.window, field) + timedelta(minutes=5)
        window = updated.window.model_copy(update={field: moved})
        fake.events[key] = updated.model_copy(update={"window": window})
        check = run(fake.verify(action))
        assert check.verdict == Verdict.UNKNOWN and check.evidence["marked"] is True


def test_only_the_first_change_may_be_rechecked(booking):
    fake, target, action = booking
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.verify(action))
    original = action.model_copy(deep=True)
    run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    with pytest.raises(ActionConflict):
        run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    action.arguments["changes"]["end"] = "2030-04-12T11:45:00+09:00"
    with pytest.raises(ActionConflict):
        run(fake.verify(action))
    with pytest.raises(ActionConflict):
        run(fake.verify(original.model_copy(update={"expected_revision": "r8"})))
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.verify(original.model_copy(update={"operation_id": uuid4()})))
    assert fake.verify_calls == 0
    assert run(fake.verify(original)).verdict == Verdict.APPLIED
    fake.now = lambda: NOW + timedelta(seconds=1)
    changed = target.refs.model_copy(update={"target_ref": "another"})
    fake.targets["sms"] = (target.model_copy(update={"refs": changed}),)
    with pytest.raises(BookingReadError, match="not_found"):
        run(fake.verify(original))
    assert fake.update_calls == fake.verify_calls == 1


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("change", ["revoked", "swapped"])
def test_replay_cannot_report_not_sent_after_dispatch(booking, concurrent, change):
    fake, target, action = booking
    fake.lose_response = True

    async def scenario():
        entered, resume = Event(), Event()

        async def pause():
            entered.set()
            await resume.wait()

        if concurrent:
            fake.before_send = pause
            delayed = create_task(
                fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE)
            )
            await wait_for(entered.wait(), timeout=2)
            fake.before_send = None

        first = await fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE)
        assert first.dispatch == "sent" and first.result.outcome == "unknown"
        if change == "revoked":
            fake.revoked.add(action.scope.account_id)
        else:
            refs = target.refs.model_copy(update={"target_ref": "other-visit"})
            fake.targets["sms"] = (target.model_copy(update={"refs": refs}),)
        with pytest.raises(ActionConflict):
            if concurrent:
                resume.set()
                await delayed
            else:
                await fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE)
        assert fake.update_calls == 1
        fake.revoked.clear()
        fake.targets["sms"] = (target,)
        assert (await fake.verify(action)).verdict == Verdict.APPLIED

    run(scenario())


def test_verification_budget_is_bound_to_the_original_change(booking):
    fake, target, action = booking
    fake.lose_response = True
    run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    # 제공자가 이후 더 긴 보장 기간과 더 많은 횟수를 제공해도 기존 작업의 한도는 그대로다.
    policy = RecheckPolicy(
        available_until=LIMIT + timedelta(hours=1), min_interval_seconds=1, max_attempts=10
    )
    support = target.calendar_support.model_copy(update={"recheck": policy})
    fake.targets["sms"] = (target.model_copy(update={"calendar_support": support}),)
    fake.offline = True
    assert run(fake.verify(action)).verdict == Verdict.UNKNOWN
    fake.offline = False
    fake.now = lambda: NOW + timedelta(milliseconds=999)
    with pytest.raises(BookingReadError, match="unavailable"):
        run(fake.verify(action))
    for second in (1, 2):
        fake.now = lambda: NOW + timedelta(seconds=second)
        assert run(fake.verify(action)).verdict == Verdict.APPLIED
    fake.now = lambda: NOW + timedelta(seconds=3)
    with pytest.raises(BookingReadError, match="unavailable"):
        run(fake.verify(action))
    assert fake.verify_calls == 3


def test_verification_stops_at_the_read_deadline(booking):
    fake, target, action = booking
    run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    policy = target.calendar_support.recheck.model_copy(
        update={"available_until": LIMIT + timedelta(hours=1)}
    )
    support = target.calendar_support.model_copy(update={"recheck": policy})
    fake.targets["sms"] = (target.model_copy(update={"calendar_support": support}),)
    fake.valid_until = policy.available_until
    fake.now = lambda: LIMIT
    with pytest.raises(BookingReadError, match="unavailable"):
        run(fake.verify(action))
    assert fake.verify_calls == 0


def test_revision_conflict_and_end_mismatch(booking):
    fake, target, action = booking
    wrong = TimeWindow(start=action.arguments["changes"]["start"], end="2030-04-12T12:00:00+09:00")
    other = target.event.model_copy(update={"revision": "r8", "window": wrong})
    key = action.scope.account_id, "dental"
    fake.events[key] = other
    rejected = run(fake.update_guarded(action, expected_target_ref=TARGET, gate=GATE))
    assert rejected.dispatch == "sent" and rejected.result.outcome == "failed"
    assert fake.events[key] == other and run(fake.verify(action)).verdict == Verdict.UNKNOWN
