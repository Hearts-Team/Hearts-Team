"""원래 문제와 재안내, 실행 결과의 각 버전을 서로 구분한다."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts.booking import BookingReadError, HandoffKey, ProposalEvidence, StaleProblem
from app.contracts.notification import PushNotification
from app.contracts.task import Scope
from mocks.proactivity import FakeNotificationHandoff, FakeProposalSupport

NOW = datetime(2030, 4, 8, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
OWNER = Scope(user_id=uuid4(), assistant_id=uuid4())
OTHER = Scope(user_id=uuid4(), assistant_id=uuid4())


def evidence(problem="original"):
    return ProposalEvidence.model_validate(
        {
            "proposal": {
                "proposal_id": uuid4(),
                "kind": "schedule_conflict",
                "message": "가상 예약이 회의와 겹쳐요.",
                "expires_at": NOW + 2 * HOUR,
            },
            "state": "active",
            "problem_ref": problem,
            "problem_started_at": NOW,
            "basis_revision": "b1",
            "hold_state": "clear",
            "source": {
                "event_id": uuid4(),
                "resource_id": "notice",
                "revision": "r1",
                "source": "messages",
                "occurred_at": NOW,
                "facts": {"subject": "가상 예약", "starts_at": NOW + 3 * HOUR},
            },
            "conflict": {"account_id": uuid4(), "event_id": "meeting", "revision": "r2"},
            "reoffer_until": NOW + HOUR,
            "reference_until": NOW + 4 * HOUR,
            "history_complete_since": NOW,
            "history_complete_until": NOW + HOUR,
        }
    )


def test_active_proposal_requires_minimal_evidence_for_its_kind():
    data = evidence().model_dump()
    for invalid in (
        {"source": None},
        {"conflict": None},
        {"history_complete_since": None},
        {"problem_started_at": NOW + HOUR},
    ):
        with pytest.raises(ValidationError):
            ProposalEvidence.model_validate(data | invalid)
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(
            {k: v for k, v in data.items() if k != "problem_started_at"}
        )
    source = data["source"]
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data | {"source": source | {"excerpt": "가상 원문"}})
    source["facts"].pop("starts_at")
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data)
    data["proposal"]["kind"] = "deadline_approaching"
    source["facts"]["deadline"] = NOW + 3 * HOUR
    with pytest.raises(ValidationError):
        ProposalEvidence.model_validate(data)
    del data["conflict"]
    assert ProposalEvidence.model_validate(data).conflict is None


def test_hold_and_late_resolution_are_shared_only_by_the_original_problem():
    async def scenario():
        service = FakeProposalSupport(now=lambda: NOW)
        first, reminder, new = evidence(), evidence(), evidence("new")
        q1, q2, q3 = (e.proposal.proposal_id for e in (first, reminder, new))
        service.add(OWNER, first)
        service.add(OTHER, first)
        assert await service.hold(OWNER, q1, "original", "accepted") == "held"
        service.add(OWNER, reminder)
        service.add(OWNER, new)
        assert (await service.inspect(OWNER, q2)).hold_state == "accepted"
        assert await service.hold(OWNER, q2, "original", "uncertain") == "held"
        assert await service.hold(OWNER, q1, "original", "accepted") == "already_held"
        assert await service.hold(OWNER, q1, "new", "accepted") == "stale"
        service.add(OWNER, first.model_copy(update={"basis_revision": "b2"}))
        current = await service.inspect(OWNER, q1)
        assert (current.basis_revision, current.hold_state) == ("b2", "uncertain")
        assert not current.can_start(NOW)
        with pytest.raises(StaleProblem):
            service.add(OWNER, first.model_copy(update={"problem_ref": "new"}))
        await service.resolve(OWNER, q1)
        await service.resolve(OWNER, q1)
        assert await service.hold(OWNER, q1, "original", "accepted") == "stale"
        resolved = await service.inspect(OWNER, q2)
        assert resolved.state == "resolved" and not resolved.can_start(NOW)
        assert await service.inspect(OWNER, q3) == new
        assert await service.inspect(OTHER, q1) == first

    asyncio.run(scenario())


def test_proven_acceptance_replaces_unknown_history_for_the_same_problem():
    service = FakeProposalSupport(now=lambda: NOW)
    item = evidence()
    service.add(OWNER, item.model_copy(update={"hold_state": "unknown"}))
    service.add(OWNER, item.model_copy(update={"hold_state": "accepted"}))
    service.add(OWNER, item)
    assert asyncio.run(service.inspect(OWNER, item.proposal.proposal_id)).hold_state == "accepted"


def test_restoring_history_must_cover_the_original_problem_across_reminders():
    async def scenario():
        now = NOW + timedelta(minutes=30)
        service = FakeProposalSupport(now=lambda: now)
        original = evidence()
        first = original.proposal.proposal_id
        gap = NOW + timedelta(minutes=20)
        partial = ProposalEvidence.model_validate(
            original.model_dump() | {"history_complete_since": gap}
        )
        assert partial.hold_state == "unknown" and not partial.can_start(now)
        service.add(OWNER, partial)
        assert (await service.inspect(OWNER, first)).hold_state == "unknown"

        # 재안내를 새 문제로 오인해 최신 문자부터의 이력만 보장한 경우.
        data = evidence().model_dump()
        data["source"]["occurred_at"] = now
        reminder = ProposalEvidence.model_validate(
            data | {"problem_started_at": gap, "history_complete_since": gap}
        )
        second = reminder.proposal.proposal_id
        service.add(OWNER, reminder)
        current = await service.inspect(OWNER, second)
        assert current.problem_started_at == NOW and current.hold_state == "unknown"
        assert not current.can_start(now)
        service.add(OWNER, original)
        for ref in (first, second):
            restored = await service.inspect(OWNER, ref)
            assert restored.hold_state == "clear" and restored.history_complete_since == NOW
            assert restored.can_start(now)

    asyncio.run(scenario())


def test_unavailable_inspection_preserves_the_proposal_until_superseded():
    async def scenario():
        service = FakeProposalSupport(now=lambda: NOW)
        item = evidence()
        ref = item.proposal.proposal_id
        service.add(OWNER, item)
        service.unavailable = True
        with pytest.raises(BookingReadError, match="unavailable"):
            await service.inspect(OWNER, ref)
        service.unavailable = False
        assert await service.inspect(OWNER, ref) == item
        assert item.can_start(NOW)
        service.add(OWNER, item.model_copy(update={"state": "superseded"}))
        replaced = await service.inspect(OWNER, ref)
        assert replaced.state == "superseded" and not replaced.can_start(NOW)

    asyncio.run(scenario())


def test_history_proposal_and_problem_reference_expire_separately():
    async def scenario():
        now = NOW
        service = FakeProposalSupport(now=lambda: now)
        item = evidence()
        service.add(OWNER, item)
        ref = item.proposal.proposal_id
        with pytest.raises(BookingReadError, match="not_found"):
            await service.inspect(OTHER, ref)
        now = item.history_complete_until
        assert (await service.inspect(OWNER, ref)).hold_state == "unknown"
        # 실행 본문이 만료돼도 접수 사실만 남을 수 있다. 원래 R의 조회는 Runtime 담당이다.
        assert await service.hold(OWNER, ref, item.problem_ref, "accepted") == "held"
        held = await service.inspect(OWNER, ref)
        assert held.state == "active" and held.hold_state == "accepted"
        assert not held.can_start(now)
        now = item.proposal.expires_at
        assert (await service.inspect(OWNER, ref)).state == "expired"
        now = item.reference_until
        with pytest.raises(BookingReadError, match="incomplete"):
            await service.inspect(OWNER, ref)
        with pytest.raises(StaleProblem):
            await service.resolve(OWNER, ref)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "kind, version",
    [("proposal", None), ("approval", 1), ("result", None), ("result", 0), ("result", True)],
)
def test_only_results_require_a_positive_version(kind, version):
    with pytest.raises(ValidationError):
        HandoffKey(kind=kind, reference_id=uuid4(), result_version=version)


def test_lost_receipt_and_late_reply_are_bound_to_one_result_version():
    async def scenario():
        now = NOW
        service = FakeNotificationHandoff(
            now=lambda: now, lookup_until=NOW + 2 * HOUR, supports_updates=True
        )
        push = PushNotification(kind="result", reference_id=uuid4(), expires_at=NOW + HOUR)
        key = HandoffKey(kind="result", reference_id=push.reference_id, result_version=1)
        assert (await service.lookup(OWNER, key)).status == "unknown"
        service.lose_next_reply = True
        with pytest.raises(TimeoutError):
            await service.submit(OWNER, push, result_version=1)
        v1 = await service.lookup(OWNER, key)
        assert v1.status == "accepted"
        assert (await service.lookup(OTHER, key)).status == "unknown"
        changed = push.model_copy(update={"expires_at": NOW + 2 * HOUR})
        assert (await service.submit(OWNER, changed, result_version=1)).status == "rejected"
        v2 = await service.submit(OWNER, push, result_version=2)
        assert await service.submit(OWNER, push, result_version=1) == v1
        assert await service.lookup(OWNER, v2.key) == v2
        assert service.accepted == [(OWNER, key), (OWNER, v2.key)]
        now = push.expires_at
        assert (await service.submit(OWNER, push, result_version=3)).status == "rejected"
        assert (await service.submit(OWNER, changed, result_version=3)).status == "rejected"
        now = v1.lookup_until
        assert (await service.lookup(OWNER, key)).status == "unknown"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "late_status, supports_updates, accepted_versions",
    [
        ("accepted", True, [1, 2]),
        ("accepted", False, [1]),
        ("not_accepted", False, [2]),
    ],
)
def test_late_receipt_and_update_support_determine_the_next_handoff(
    late_status, supports_updates, accepted_versions
):
    async def scenario():
        service = FakeNotificationHandoff(
            now=lambda: NOW, lookup_until=NOW + HOUR, supports_updates=supports_updates
        )
        push = PushNotification(kind="result", reference_id=uuid4(), expires_at=NOW + HOUR)
        v1 = HandoffKey(kind="result", reference_id=push.reference_id, result_version=1)
        v2 = HandoffKey(kind="result", reference_id=push.reference_id, result_version=2)

        # 버전 간 순서는 호출자가 결정한다. 여기서는 대역의 조회 결과로 인계 조건을 대조한다.
        async def offer_update():
            first = await service.lookup(OWNER, v1)
            if first.status == "not_accepted" or (
                first.status == "accepted" and service.supports_updates
            ):
                return await service.submit(OWNER, push, result_version=2)
            return None

        service.next_status = "unknown"
        service.lose_next_reply = True
        with pytest.raises(TimeoutError):
            await service.submit(OWNER, push, result_version=1)
        assert NOW < service.lookup_until
        assert (await service.lookup(OWNER, v1)).status == "unknown"
        assert await offer_update() is None
        assert service.accepted == []
        with pytest.raises(ValueError):
            service.settle(OTHER, v1, late_status, attempt=1)
        service.settle(OWNER, v1, late_status, attempt=1)
        assert (await service.lookup(OWNER, v2)).status == "unknown"
        await offer_update()
        service.settle(OWNER, v1, late_status, attempt=1)
        assert (await service.lookup(OWNER, v1)).status == late_status
        assert (await service.lookup(OWNER, v2)).status == (
            "accepted" if 2 in accepted_versions else "unknown"
        )
        assert [key.result_version for _, key in service.accepted] == accepted_versions

    asyncio.run(scenario())


def test_late_duplicate_cannot_settle_a_new_attempt_on_the_same_key():
    async def scenario():
        service = FakeNotificationHandoff(now=lambda: NOW, lookup_until=NOW + HOUR)
        push = PushNotification(kind="result", reference_id=uuid4(), expires_at=NOW + HOUR)
        service.next_status = "unknown"
        first = await service.submit(OWNER, push, result_version=1)
        service.settle(OWNER, first.key, "not_accepted", attempt=1)
        service.next_status = "unknown"
        retry = await service.submit(OWNER, push, result_version=1)
        assert retry.key == first.key and retry.status == "unknown"
        with pytest.raises(ValueError):
            service.settle(OWNER, first.key, "not_accepted", attempt=1)
        assert await service.lookup(OWNER, first.key) == retry
        assert await service.submit(OWNER, push, result_version=1) == retry
        service.settle(OWNER, retry.key, "accepted", attempt=2)
        assert (await service.lookup(OWNER, retry.key)).status == "accepted"
        assert service.accepted == [(OWNER, retry.key)]

    asyncio.run(scenario())


def test_only_proven_non_acceptance_can_be_retried():
    async def scenario():
        service = FakeNotificationHandoff(now=lambda: NOW, lookup_until=NOW + HOUR)
        for status in ("not_accepted", "unknown", "rejected"):
            push = PushNotification(kind="approval", reference_id=uuid4(), expires_at=NOW + HOUR)
            service.next_status = status
            first = await service.submit(OWNER, push, result_version=None)
            assert (await service.lookup(OWNER, first.key)).status == status
            retry = await service.submit(OWNER, push, result_version=None)
            assert retry.status == ("accepted" if status == "not_accepted" else status)
        assert len(service.accepted) == 1

    asyncio.run(scenario())
