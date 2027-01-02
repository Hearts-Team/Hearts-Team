"""예약이 아닌 원본 변경도 동일한 제안 접수와 재안내 규칙을 사용한다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Proposal, Scope
from app.contracts.booking import ProposalEvidence as LegacyEvidence
from app.contracts.proactivity import ProposalEvidence, ResourceChangeProposal, StaleProblem
from mocks.proactivity import FakeProposalSupport

NOW = datetime(2030, 4, 8, 1, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)


def resource_change():
    return {
        "proposal": {
            "proposal_id": uuid4(),
            "kind": "resource_changed",
            "message": "가상 배송 상태가 바뀌었어요.",
            "expires_at": LATER,
        },
        "state": "active",
        "problem_ref": "shipment-1",
        "problem_started_at": NOW,
        "basis_revision": "b1",
        "hold_state": "clear",
        "source": {
            "event_id": uuid4(),
            "resource_id": "parcel-1",
            "revision": "r2",
            "source": "messages",
            "occurred_at": NOW,
            "facts": {"subject": "가상 배송"},
        },
        "reoffer_until": LATER,
        "reference_until": LATER,
        "history_complete_since": NOW,
        "history_complete_until": LATER,
    }


def test_resource_change_reuses_inspection_and_holds_across_reminders():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    service = FakeProposalSupport(now=lambda: NOW)
    data = resource_change()
    item = ProposalEvidence.model_validate(data)
    assert LegacyEvidence is ProposalEvidence
    assert isinstance(item.proposal, ResourceChangeProposal)
    assert ProposalEvidence.model_validate_json(item.model_dump_json()) == item
    with pytest.raises(ValidationError):
        Proposal.model_validate(data["proposal"])

    async def scenario():
        service.add(scope, item)
        ref = item.proposal.proposal_id
        assert (await service.inspect(scope, ref)).can_start(NOW)
        assert await service.hold(scope, ref, item.problem_ref, "accepted") == "held"
        reminder = ProposalEvidence.model_validate(resource_change())
        service.add(scope, reminder)
        current = await service.inspect(scope, reminder.proposal.proposal_id)
        assert current.hold_state == "accepted" and not current.can_start(NOW)
        await service.resolve(scope, ref)
        assert (await service.inspect(scope, reminder.proposal.proposal_id)).state == "resolved"

    asyncio.run(scenario())


def test_resource_change_requires_a_source_and_complete_history():
    data = resource_change()
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data | {"source": None})
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data | {"history_complete_since": None})
    gap = NOW + timedelta(minutes=10)
    item = ProposalEvidence.model_validate(data | {"history_complete_since": gap})
    assert item.hold_state == "unknown" and not item.can_start(gap)


@pytest.mark.parametrize("field", ["starts_at", "deadline", "excerpt"])
def test_resource_change_rejects_schedule_evidence_and_raw_text(field):
    data = resource_change()
    data["source"]["facts"][field] = LATER if field != "excerpt" else "가상 원문"
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data)


def test_a_resource_change_cannot_replace_an_existing_deadline():
    scope = Scope(user_id=uuid4(), assistant_id=uuid4())
    service = FakeProposalSupport(now=lambda: NOW)
    data = resource_change()
    replacement = ProposalEvidence.model_validate(data)
    data["proposal"]["kind"] = "deadline_approaching"
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data)
    data["source"]["facts"]["deadline"] = LATER
    original = ProposalEvidence.model_validate(data)
    service.add(scope, original)
    with pytest.raises(StaleProblem):
        service.add(scope, replacement)
    assert asyncio.run(service.inspect(scope, original.proposal.proposal_id)) == original
