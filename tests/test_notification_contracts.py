"""가상 알림 두 건으로 앱과 서버가 같은 규격을 읽는지 확인한다. 발신과 계정 연결은 없다."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import (
    BookingApproval,
    BookingDecision,
    BookingResult,
    IncomingNotification,
    NotificationFacts,
    PreferenceAnswer,
    Proposal,
    ProposalCheck,
    PushNotification,
    TimeWindow,
)

EXAMPLES = Path(__file__).parents[1] / "examples" / "notifications"


@pytest.mark.parametrize("name", ["dental", "checkup"])
def test_mobile_examples(name):
    scene = json.loads((EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    IncomingNotification.model_validate(scene["notification"])
    proposal = Proposal.model_validate(scene["proposal"])
    ProposalCheck.model_validate(scene["check"])
    offer = BookingApproval.model_validate(scene["approval"])
    decision = BookingDecision.model_validate(scene["decision"])
    result = BookingResult.model_validate(scene["result"])
    pushes = [PushNotification.model_validate(p) for p in scene["pushes"]]
    assert [(p.kind, p.reference_id) for p in pushes] == [
        ("proposal", proposal.proposal_id),
        ("approval", offer.approval_id),
        ("result", offer.run_id),
    ]
    assert decision.approval_id == offer.approval_id
    assert decision.option_id == "confirm_within_limits"
    assert result.confirmed_start is not None
    assert any(
        w.start <= result.confirmed_start < w.end
        and (result.confirmed_end is None or result.confirmed_end <= w.end)
        for w in offer.allowed_windows
    )
    if name == "dental":
        assert proposal.kind == "schedule_conflict" and result.calendar == "updated"
    else:
        answer = PreferenceAnswer.model_validate(scene["preference"])
        assert proposal.kind == "deadline_approaching" and answer.option_id == "morning"
        assert result.confirmed_start.hour < 12 and result.calendar == "not_requested"


@pytest.mark.parametrize(
    "fields",
    [
        {"approve": True},
        {"approve": "true", "option_id": "inquire_only"},
        {"approve": False, "option_id": "confirm_within_limits"},
        {"approve": True, "option_id": "inquire_only", "edits": {"restrictions": ""}},
        {"approve": True, "option_id": "inquire_only", "calendar_effect": "create"},
    ],
)
def test_decision_cannot_grant_extra_permissions(fields):
    with pytest.raises(ValidationError):
        BookingDecision(approval_id=uuid4(), **fields)


def test_rejection_is_not_inquiry():
    ref = uuid4()
    inquiry = BookingDecision(approval_id=ref, approve=True, option_id="inquire_only")
    rejection = BookingDecision(approval_id=ref, approve=False)
    assert inquiry.approve and rejection.option_id is None


@pytest.mark.parametrize(
    "end",
    [
        "2030-04-09T10:00:00",
        "2030-04-09T00:00:00Z",
        "2030-04-09T08:59:00+09:00",
    ],
)
def test_window_requires_timezone_and_positive_duration(end):
    with pytest.raises(ValidationError):
        TimeWindow.model_validate({"start": "2030-04-09T09:00:00+09:00", "end": end})


@pytest.mark.parametrize(
    "fields",
    [
        {"outcome": "ANSWERED", "calendar": "created"},
        {"outcome": "UNKNOWN", "confirmed_start": "2030-04-09T10:00:00Z"},
        {"outcome": "CONFIRMED", "calendar": "updated"},
        {"outcome": "ALTERNATIVE"},
    ],
)
def test_result_cannot_imply_unverified_success(fields):
    with pytest.raises(ValidationError):
        BookingResult(summary="가상 검진", **fields)


def test_calendar_failure_does_not_undo_booking():
    result = BookingResult.model_validate(
        {
            "outcome": "CONFIRMED",
            "confirmed_start": "2030-04-09T10:00:00+09:00",
            "calendar": "failed",
            "summary": "예약 확정. 일정은 반영하지 못했습니다.",
        }
    )
    assert result.outcome == "CONFIRMED" and result.calendar == "failed"


def test_event_payload_refuses_raw_notification():
    with pytest.raises(ValidationError):
        NotificationFacts.model_validate({"subject": "가상치과 예약", "excerpt": "가상 원문"})


def test_push_cannot_carry_message_body():
    with pytest.raises(ValidationError):
        PushNotification.model_validate(
            {
                "kind": "result",
                "reference_id": uuid4(),
                "expires_at": "2030-04-09T10:00:00Z",
                "text": "검진 결과",
            }
        )
