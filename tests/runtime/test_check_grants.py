"""승인한 선택과 같은 조건만 한 번 허용한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.contracts import BookingDecision, TimeWindow
from app.runtime.checks import validate_candidate
from app.runtime.grants import Grant, calendar_promise, select_option

from .check_fakes import CheckExample
from .test_check_approval import evidence_for, save


def candidate_for(scene):
    draft = validate_candidate(
        evidence_for(scene), scene.permissions, "confirm_within_limits", scene.now()
    )
    saved, approval, _ = save(scene, draft)
    decision = BookingDecision(
        approval_id=approval.approval_id, approve=True, option_id="confirm_within_limits"
    )
    return saved, decision


def test_only_selected_effects_are_granted():
    scene = CheckExample()
    candidate, decision = candidate_for(scene)
    now = scene.now()
    grant = select_option(candidate, decision, now)
    assert grant.phone.operation_id == candidate.operation_id
    assert grant.phone.requirements == scene.confirm.requirements
    assert grant.phone.max_calls == grant.phone.max_confirmations == 1
    req = grant.phone.requirements
    morning = req.windows[-1]
    assert (morning.start.hour, morning.end.hour, req.duration_minutes) == (9, 12, 30)
    for hour, minute, duration, allowed in (
        (9, 0, 30, True),
        (11, 30, 30, True),
        (11, 50, 30, False),
        (12, 0, 30, False),
        (11, 30, 15, False),
    ):
        start = morning.start.replace(hour=hour, minute=minute)
        slot = TimeWindow(start=start, end=start + timedelta(minutes=duration))
        assert req.allows_window(slot) is allowed, slot
    assert grant.calendar.account_id == scene.account.account_id
    assert grant.calendar.event_id == scene.target.event.event_id
    assert grant.calendar.expected_revision == scene.target.event.revision
    assert grant.calendar.fields == ("start", "end") and grant.calendar.max_updates == 1
    assert grant.calendar.send_before == scene.calendar_before
    assert not hasattr(grant.calendar, "operation_id")
    raw = grant.model_dump_json()
    assert Grant.model_validate_json(raw) == select_option(candidate, decision, now)
    assert all(p.disclosure.value_ref not in raw for p in scene.permissions)

    ask = decision.model_copy(update={"option_id": "inquire_only"})
    inquiry = select_option(candidate, ask, now)
    assert inquiry.phone.requirements == scene.inquiry.requirements
    assert inquiry.phone.max_confirmations == 0 and inquiry.calendar is None
    for ref in (
        scene.target.refs.target_ref,
        scene.target.refs.booking_ref,
        scene.target.refs.event_id,
    ):
        assert ref not in inquiry.model_dump_json()
    with pytest.raises(ValueError):
        Grant.model_validate(inquiry.model_dump() | {"calendar": grant.calendar})
    rejected = BookingDecision(approval_id=decision.approval_id, approve=False)
    assert select_option(candidate, rejected, now) is None
    scene.assert_read_only()


def test_no_implied_calendar_or_unavailable_choice():
    dental = CheckExample()
    dental.calendar_before = None
    saved, choice = candidate_for(dental)
    phone_only = select_option(saved, choice, dental.now())
    assert saved.view.approval.calendar_effect == "none"
    assert phone_only.phone.requirements.purpose == "reschedule" and phone_only.calendar is None
    with pytest.raises(ValueError):
        calendar_promise(phone_only, saved)
    dental.assert_read_only()

    scene = CheckExample("checkup")
    candidate, decision = candidate_for(scene)
    grant = select_option(candidate, decision, scene.now())
    assert grant.phone.requirements == scene.confirm.requirements
    assert grant.phone.requirements.purpose == "book" and grant.calendar is None
    for invalid in ({"option_id": "inquire_only"}, {"approval_id": uuid4()}):
        with pytest.raises(ValueError):
            select_option(candidate, decision.model_copy(update=invalid), scene.now())
    with pytest.raises(ValueError):
        select_option(candidate, decision, candidate.view.approval.expires_at)
    with pytest.raises(ValueError):
        select_option(candidate, decision, scene.now().replace(tzinfo=None))
    wrong = scene.scope.model_copy(update={"account_id": uuid4()})
    with pytest.raises(ValueError):
        select_option(candidate.model_copy(update={"owner": wrong}), decision, scene.now())
    scene.assert_read_only()
