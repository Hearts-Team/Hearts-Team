"""저장된 후보의 표시와 실제로 검증된 선택별 조건은 분리되지 않는다."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from app.contracts import Action, Approval, BookingApproval
from app.contracts.booking import DisclosurePermission
from app.runtime.check_approval import SavedCandidate
from app.runtime.check_selection import CheckSelection
from app.runtime.check_state import identify_target
from app.runtime.checks import (
    CheckContext,
    TargetEvidence,
    booking_objective,
    validate_candidate,
)

from .check_fakes import CheckExample
from .test_proposal_checks import limits_for


def evidence_for(scene):
    context = CheckContext(
        owner=scene.scope,
        run_id=scene.run_id,
        task_id=scene.task.task_id,
        account=scene.account,
        basis=scene.basis.model_copy(update={"hold_state": "accepted"}),
        limits=limits_for(scene),
    )

    async def assess():
        return tuple(
            [
                (call, await scene.phone.assess(scene.scope, call.requirements))
                for call in (scene.inquiry, scene.confirm)
                if call is not None
            ]
        )

    return TargetEvidence(
        context=context,
        target=scene.target,
        synced_at=scene.now(),
        valid_until=scene.dial_before,
        assessed=asyncio.run(assess()),
    )


def save(scene, draft):
    op = uuid4()
    candidate = draft.model_copy(update={"operation_id": op})
    approval = Approval(
        action=Action(
            operation_id=op,
            task_id=scene.task.task_id,
            scope=scene.scope,
            tool_name="propose_booking",
            arguments={"candidate_id": str(op)},
        ),
        approval_id=uuid4(),
        expires_at=scene.now() + timedelta(minutes=15),
    )
    selection = CheckSelection()
    selection.bind(scene.task, scene.run_id, candidate.context.basis, candidate.context.limits)
    selection.account = scene.account
    if scene.target.refs.target_ref:
        selection.target_key = identify_target(scene.scope, scene.target.refs)
    selection.candidate_id = op
    saved = SavedCandidate.build(candidate, approval, 2)
    saved.validate_for(approval, selection, 2)
    return saved, approval, selection


def test_objective_promises_only_what_each_choice_can_keep():
    both = ("inquire_only", "confirm_within_limits")
    ask = (
        "문의만 선택하면 한 번 전화해 시간만 묻고 "
        "개인정보를 제공하거나 예약과 일정을 변경하지 않습니다."
    )
    told = "어떤 예약인지 확인하려고 상대에게 기존 예약 시각을 알립니다."
    move = "한 번 전화해 30분 전체가 허용 시간 안에 들면 예약 변경 한 건을 바로 확정합니다."
    terms = {"reschedule": True, "duration": 30}
    assert booking_objective(both, calendar=True, **terms) == " ".join(
        [move, told, "변경이 확인되면 기존 일정 한 건도 옮깁니다.", ask]
    )
    assert booking_objective(both[1:], calendar=False, **terms) == " ".join(
        [move, told, "캘린더 일정은 바꾸지 않습니다."]
    )
    # 새 예약은 길이를 모를 수 있다. 전체가 들어간다고 하지 않고 시작만 약속한다.
    book = booking_objective(both, reschedule=False, duration=None, calendar=False)
    assert book == (
        "한 번 전화해 허용 시간 안에 시작하는 신규 예약 한 건을 바로 확정합니다. "
        "상대가 끝나는 시각을 말하면 그 시각도 허용 시간 안이어야 합니다. "
        "캘린더 일정은 바꾸지 않습니다. " + ask
    )
    limit = BookingApproval.model_fields["objective"].metadata
    longest = booking_objective(both, reschedule=True, duration=1440, calendar=True)
    assert len(longest) <= next(m.max_length for m in limit if hasattr(m, "max_length"))


def test_display_matches_bound_candidate_and_fresh_evidence():
    scene = CheckExample()
    evidence = evidence_for(scene)
    draft = validate_candidate(evidence, scene.permissions, "confirm_within_limits", scene.now())
    saved, approval, selection = save(scene, draft)
    raw = saved.model_dump_json()
    for hidden in (
        scene.target.destination,
        scene.basis.proposal.message,
        "synthetic-1",
        "02-000-0000",
    ):
        assert hidden not in raw
    restored = SavedCandidate.model_validate_json(raw)
    assert restored == saved and restored.matches(draft)
    view = restored.view
    assert view.allowed_options == ("inquire_only", "confirm_within_limits")
    assert view.approval.destination.startswith("가상치과")
    assert (
        view.approval.calendar_effect == "update" and view.calendar_before == scene.calendar_before
    )
    assert view.duration_minutes == 30 and "30분" in view.approval.objective
    assert view.approval.disclosure_fields == ("name",)
    assert view.approval.expires_at == approval.expires_at < draft.expires_at
    assert restored.matches(draft.model_copy(update={"expires_at": approval.expires_at}))
    shorter = approval.expires_at - timedelta(seconds=1)
    assert not restored.matches(draft.model_copy(update={"expires_at": shorter}))
    changed = scene.target.model_copy(update={"destination": "가상치과 02-000-0001"})
    assert not restored.matches(draft.model_copy(update={"target": changed}))
    with pytest.raises(ValueError):
        saved.validate_for(approval.model_copy(update={"approval_id": uuid4()}), selection, 2)
    with pytest.raises(ValueError):
        saved.validate_for(approval, selection, 3)
    altered = saved.model_dump(mode="json")
    altered["view"]["approval"]["objective"] = "확인 없이 예약을 변경합니다."
    with pytest.raises(ValueError):
        SavedCandidate.model_validate(altered)
    for field in ("duration_minutes", "calendar_before"):
        altered = saved.model_dump(mode="json")
        altered["view"][field] = None
        with pytest.raises(ValueError):
            SavedCandidate.model_validate(altered)
    scene.assert_read_only()


def test_inquiry_is_independent_of_confirmation_support_and_disclosure():
    scene = CheckExample()
    evidence = evidence_for(scene)
    inquiry, (call, support) = evidence.assessed
    missing_time = support.model_copy(
        update={"reports": tuple(fact for fact in support.reports if fact != "confirmation_time")}
    )
    restricted = evidence.model_copy(update={"assessed": (inquiry, (call, missing_time))})
    draft = validate_candidate(restricted, scene.permissions, "confirm_within_limits", scene.now())
    assert draft == validate_candidate(evidence, (), "confirm_within_limits", scene.now())
    (permission,) = scene.permissions
    with pytest.raises(ValueError, match="source"):
        DisclosurePermission.model_validate(permission.model_dump(exclude={"source"}))
    for change in (
        {"about_user": False},
        {"branch_ref": "other-branch"},
        {"contact_ref": "other-contact"},
        {"permitted": False},
        {"valid_until": scene.now()},
    ):
        invalid = permission.model_copy(update=change)
        assert (
            validate_candidate(evidence, (invalid,), "confirm_within_limits", scene.now()) == draft
        )

    # 기존 일정의 길이만으로 새 예약 길이를 추정하지 않는다.
    old_duration = scene.target.duration.model_copy(
        update={"source": "calendar", "applies_to_new_slot": False}
    )
    for duration in (None, old_duration):
        target = scene.target.model_copy(update={"duration": duration})
        request = evidence.context.call_for(target, "confirm_within_limits")
        assert request.requirements.duration_minutes is None
        incomplete = evidence.model_copy(
            update={"target": target, "assessed": (inquiry, (request, support))}
        )
        reduced = validate_candidate(
            incomplete, scene.permissions, "confirm_within_limits", scene.now()
        )
        assert reduced.calls == (scene.inquiry,)
    saved, _, _ = save(scene, draft)
    view = saved.view
    assert view.allowed_options == ("inquire_only",)
    assert view.duration_minutes is view.calendar_before is view.confirm_before is None
    assert view.approval.calendar_effect == "none" and not view.approval.disclosure_fields
    assert draft.calls == (scene.inquiry,)
    scene.assert_read_only()
