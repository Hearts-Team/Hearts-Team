"""실제 제안 저장소와 개입 판단을 가상 원본·이력에 연결한다."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem
from app.proactivity.store import Store, metadata
from app.runtime.checks import CheckLimits
from app.runtime.proposal_source import StoredProposalSource

from .check_fakes import CheckExample


@pytest.fixture
def engine(tmp_path):
    db = sa.create_engine(f"sqlite:///{tmp_path}/proposals.db", hide_parameters=True)
    metadata.create_all(db)
    try:
        yield db
    finally:
        db.dispose()


def stored(engine, scene):
    basis = scene.basis
    store = Store(engine, now=scene.now)
    store.add_proposal(
        scene.scope,
        basis.proposal,
        basis.source.event_id,
        conflict=basis.conflict,
        deadline=basis.source.facts.deadline,
    )
    limits = CheckLimits(
        purpose="reschedule" if basis.conflict else "book",
        windows=scene.windows,
        disclosures=(),
        dial_before=scene.dial_before,
        confirm_before=scene.dial_before,
        synced_since=scene.now(),
        original_period=scene.target.event.window if scene.target.event else None,
    )
    return StoredProposalSource(
        store=store,
        evidence=scene.proposals,
        resources=scene.resources,
        calendar=scene.resources,
        limits=limits,
        now=scene.now,
    )


def test_stored_owner_conflict_and_problem_hold(engine):
    scene = CheckExample()
    provider = stored(engine, scene)
    owner, basis = scene.scope, scene.basis
    pid, ref = basis.proposal.proposal_id, basis.problem_ref
    reads = scene.resources.list_events = AsyncMock(wraps=scene.resources.list_events)

    async def scenario():
        with pytest.raises(ResourceReadError, match="not_found"):
            await provider.inspect(owner.model_copy(update={"assistant_id": uuid4()}), pid)
        scene.resources.revoked.add(scene.account.account_id)
        with pytest.raises(ResourceReadError, match="revoked"):
            await provider.inspect(owner, pid)
        reads.assert_not_awaited()
        scene.resources.revoked.clear()
        assert await provider.inspect(owner, pid) == basis
        selected = owner.model_copy(update={"account_id": scene.account.account_id})
        reads.assert_awaited_once_with(selected, scene.target.event.window)
        assert await provider.hold(owner, pid, "other", "accepted") == "stale"
        assert await provider.hold(owner, pid, ref, "accepted") == "held"
        held = await provider.inspect(owner, pid)
        assert held == basis.model_copy(update={"hold_state": "accepted"})
        assert not held.can_start(scene.now())
        assert await provider.hold(owner, pid, ref, "uncertain") == "held"
        assert await provider.hold(owner, pid, ref, "accepted") == "already_held"
        assert (await provider.inspect(owner, pid)).hold_state == "uncertain"
        assert await asyncio.to_thread(provider.store.resolve_proposal, owner, pid)
        with pytest.raises(StaleProblem):
            await provider.inspect(owner, pid)
        assert await provider.hold(owner, pid, ref, "accepted") == "stale"

    asyncio.run(scenario())
    scene.assert_read_only()


def test_recheck_rejects_unlinked_partial_uncertain_and_changed_conflicts(engine):
    scene = CheckExample()
    provider = stored(engine, scene)
    basis, owner = scene.basis, scene.scope
    pid = basis.proposal.proposal_id
    events = scene.resources.events
    key = (basis.conflict.account_id, basis.conflict.event_id)
    meeting = events[key]

    async def scenario():
        other = basis.source.model_copy(update={"event_id": uuid4()})
        scene.proposals.add(owner, basis.model_copy(update={"source": other}))
        with pytest.raises(StaleProblem):
            await provider.inspect(owner, pid)
        scene.proposals.add(owner, basis)

        # 원래 일정이 없으면 find가 추정하는 3시간을 30분 조회로 보장할 수 없다.
        original = (key[0], scene.target.event.event_id)
        del events[original]
        with pytest.raises(ResourceReadError, match="incomplete"):
            await provider.inspect(owner, pid)
        events[original] = scene.target.event
        day = meeting.window.start.replace(hour=0)
        whole_day = meeting.window.model_copy(update={"start": day, "end": day + timedelta(days=1)})
        events[key] = meeting.model_copy(update={"window": whole_day})
        with pytest.raises(ResourceReadError, match="incomplete"):
            await provider.inspect(owner, pid)
        # 예약 이름을 포함하면 find가 회의까지 예약 자체로 분류할 수 있다.
        for title in (meeting.title, "가상치과 예약 관련 팀 회의"):
            events[key] = meeting.model_copy(update={"title": title, "revision": "changed"})
            with pytest.raises(StaleProblem) as changed:
                await provider.inspect(owner, pid)
            assert changed.type is StaleProblem  # ResolvedProblem으로 처리하면 안 된다.

        events[key] = meeting
        read = scene.resources.list_events

        async def changed_during_read(scope, period):
            data = await read(scope, period)
            scene.proposals.add(owner, basis.model_copy(update={"basis_revision": "b2"}))
            return data

        scene.resources.list_events = changed_during_read
        for deleted in (False, True):
            if deleted:
                del events[key]
            scene.proposals.add(owner, basis)
            with pytest.raises(StaleProblem) as changed:
                await provider.inspect(owner, pid)
            assert changed.type is StaleProblem

    asyncio.run(scenario())
    scene.assert_read_only()


def test_deadline_uses_stored_time_without_choosing_a_calendar(engine):
    scene = CheckExample("checkup")
    provider = stored(engine, scene)
    basis, owner = scene.basis, scene.scope
    pid = basis.proposal.proposal_id
    scene.resources.list_events = AsyncMock(side_effect=AssertionError("마감 판정 중 일정 조회"))

    async def scenario():
        assert await provider.inspect(owner, pid) == basis
        facts = basis.source.facts.model_copy(update={"deadline": scene.clock + timedelta(hours=1)})
        changed = basis.source.model_copy(update={"facts": facts})
        scene.proposals.add(owner, basis.model_copy(update={"source": changed}))
        with pytest.raises(StaleProblem):
            await provider.inspect(owner, pid)
        # 원인·저장 마감이 일치해도 아직 임박하지 않으면 받지 않는다.
        scene.clock -= timedelta(days=1)
        early = basis.source.model_copy(update={"occurred_at": scene.now()})
        scene.proposals.add(
            owner,
            basis.model_copy(
                update={
                    "source": early,
                    "problem_started_at": scene.now(),
                    "history_complete_since": scene.now(),
                }
            ),
        )
        with pytest.raises(StaleProblem):
            await provider.inspect(owner, pid)
        scene.resources.list_events.assert_not_awaited()

    asyncio.run(scenario())
    scene.assert_read_only()
