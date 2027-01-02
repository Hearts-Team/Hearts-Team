"""앱 승인 표시, 서버 근거와 #145 예시 사이의 경계를 검증한다."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import (
    BookingApproval,
    BookingApprovalView,
    BookingDecision,
    BookingResult,
    BookingViewState,
    Scope,
)
from app.contracts.booking import (
    ApprovedCall,
    CallEvidence,
    CallSupport,
    DisclosurePermission,
    ProposalEvidence,
    TargetCandidate,
)

EXAMPLES = Path(__file__).parents[1] / "examples" / "notifications"


@pytest.fixture
def view():
    return json.loads((EXAMPLES / "booking/dental-view.json").read_text())


def test_versioned_view_keeps_existing_approval_and_decision_shapes(view):
    original = json.loads((EXAMPLES / "dental.json").read_text())
    card = BookingApprovalView.model_validate(view)
    assert card.approval == BookingApproval.model_validate(original["approval"])
    assert card.accepts(BookingDecision.model_validate(original["decision"]))
    assert card.accepts(BookingDecision(approval_id=card.approval.approval_id, approve=False))
    assert not card.accepts(BookingDecision(approval_id=uuid4(), approve=False))
    assert BookingApprovalView.model_validate_json(card.model_dump_json()) == card
    with pytest.raises(ValidationError):
        BookingApproval.model_validate(view)
    with pytest.raises(ValidationError):
        BookingDecision.model_validate(original["decision"] | {"allowed_options": []})


@pytest.mark.parametrize(
    "invalid",
    [
        {"allowed_options": []},
        {"allowed_options": ["inquire_only", "inquire_only"]},
        {"allowed_options": ["inquire_only"]},
        {"reason": "reconfirm"},
        {"duration_minutes": 0},
        {"duration_minutes": 241},
        {"duration_minutes": None},
        {"dial_before": "2030-04-08T10:15:00+09:00"},
        {"confirm_before": None},
        {"calendar_before": None},
        {"dial_before": "2030-04-08T10:31:00"},
        {"view_version": True},
        {"target_ref": "internal"},
    ],
)
def test_invalid_or_private_approval_fields_are_rejected(view, invalid):
    with pytest.raises(ValidationError):
        BookingApprovalView.model_validate(view | invalid)


def test_inquiry_only_and_same_choice_reconfirmation(view):
    view.update(
        approval=view["approval"]
        | {
            "objective": "전화로 가능한 시간만 묻습니다. 예약과 일정은 바뀌지 않습니다.",
            "calendar_effect": "none",
            "disclosure_fields": [],
        },
        allowed_options=["inquire_only"],
        confirm_before=None,
        calendar_before=None,
    )
    current = BookingApprovalView.model_validate(view)
    approve = dict(approval_id=current.approval.approval_id, approve=True)
    assert current.accepts(BookingDecision(**approve, option_id="inquire_only"))
    assert not current.accepts(BookingDecision(**approve, option_id="confirm_within_limits"))
    view.update(reason="reconfirm")
    previous = BookingDecision(approval_id=uuid4(), approve=True, option_id="inquire_only")
    state = BookingViewState(current=view, latest_decision=previous, view_version=2)
    assert state.current.approval.approval_id != previous.approval_id
    with pytest.raises(ValidationError):
        BookingViewState(current=view, latest_decision=None, view_version=2)
    with pytest.raises(ValidationError):
        BookingViewState(
            current=view,
            latest_decision=BookingDecision(**approve, option_id="inquire_only"),
            view_version=2,
        )


def test_pending_alternative_requires_an_earlier_confirmation_request(view):
    previous = BookingDecision(approval_id=uuid4(), approve=True, option_id="confirm_within_limits")
    card = view | {
        "reason": "alternative",
        "view_version": 4,
        "allowed_options": ["confirm_within_limits"],
        "approval": view["approval"]
        | {
            "objective": "오후 2시로 바로 확정하기 위해 다시 전화하고 변경이 확인되면 일정도 옮깁니다.",
            "allowed_windows": [
                {"start": "2030-04-12T14:00:00+09:00", "end": "2030-04-12T14:30:00+09:00"}
            ],
        },
    }
    state = BookingViewState(current=card, latest_decision=previous, view_version=4)
    assert BookingViewState.model_validate_json(state.model_dump_json()) == state
    assert (
        state.current.approval.allowed_windows
        != BookingApproval.model_validate(view["approval"]).allowed_windows
    )
    assert "다시 전화" in state.current.approval.objective
    run_id = state.current.approval.run_id
    initial = view | {"approval": view["approval"] | {"approval_id": previous.approval_id}}
    old = BookingViewState(current=initial, view_version=2)
    assert state.compare_to(old, run_id=run_id) == "replace"
    assert old.compare_to(state, run_id=run_id) == "ignore"
    assert state.compare_to(state, run_id=run_id) == "ignore"
    conflict = BookingViewState(view_version=4, latest_decision=previous)
    assert conflict.compare_to(state, run_id=run_id) == "refresh"
    with pytest.raises(ValueError):
        state.compare_to(old, run_id=uuid4())
    with pytest.raises(ValidationError):
        BookingViewState(current=card, latest_decision=previous, view_version=5)
    inquiry = BookingDecision(approval_id=uuid4(), approve=True, option_id="inquire_only")
    with pytest.raises(ValidationError):
        BookingViewState(current=card, latest_decision=inquiry, view_version=4)


@pytest.mark.parametrize("reason", ["initial", "changed", "alternative", "reconfirm"])
@pytest.mark.parametrize("option", [None, "inquire_only"])
def test_no_confirmation_after_decline_or_inquiry(view, reason, option):
    previous = BookingDecision(approval_id=uuid4(), approve=option is not None, option_id=option)
    card = view | {"reason": reason, "allowed_options": ["confirm_within_limits"]}
    with pytest.raises(ValidationError):
        BookingViewState(current=card, latest_decision=previous, view_version=2)
    assert BookingViewState(view_version=3, latest_decision=previous).current is None


@pytest.mark.parametrize("name", ["dental", "checkup"])
def test_public_example_matches_the_provider_evidence(name):
    original = json.loads((EXAMPLES / f"{name}.json").read_text())
    raw = json.loads((EXAMPLES / "booking" / f"{name}-evidence.json").read_text())
    proposal = ProposalEvidence.model_validate(raw["proposal_evidence"])
    call = ApprovedCall.model_validate(raw["approved_call"])
    support = CallSupport.model_validate(raw["support"])
    report = CallEvidence.model_validate(raw["report"])
    for dto in (proposal, call, support, report):
        assert type(dto).model_validate_json(dto.model_dump_json()) == dto
    assert proposal.proposal.model_dump(mode="json") == original["proposal"]
    assert proposal.can_start(proposal.source.occurred_at)
    assert "excerpt" not in proposal.model_dump_json()
    approval = BookingApproval.model_validate(original["approval"])
    result = BookingResult.model_validate(original["result"])
    req = call.requirements
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    permissions = tuple(DisclosurePermission(owner=owner, **p) for p in raw["permissions"])
    assert call.permits_disclosure(owner, permissions, proposal.source.occurred_at)
    assert support.allows(req, proposal.source.occurred_at)
    decision = BookingDecision.model_validate(original["decision"])
    assert decision.approve and req.mode == decision.option_id
    assert req.windows == approval.allowed_windows
    assert req.disclosure_fields == approval.disclosure_fields
    assert report.confirmed_at < req.confirm_before
    assert (report.start, report.end) == (result.confirmed_start, result.confirmed_end)
    if name == "checkup":
        assert proposal.source.facts.deadline and proposal.conflict is None
        assert req.purpose == "book" and report.effect == "booked" and req.target_ref is None
        assert approval.calendar_effect == "none" and "candidate" not in raw
    else:
        candidate = TargetCandidate.model_validate(raw["candidate"])
        assert candidate.matches_call(req)
        assert candidate.destination == approval.destination
        assert req.purpose == "reschedule" and report.effect == "rescheduled"
        assert req.target_ref == raw["candidate"]["refs"]["target_ref"]
        assert approval.calendar_effect == "update"
