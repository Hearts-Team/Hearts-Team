"""Proactivity가 문자에서 만든 제안을 Runtime이 그대로 확인하고 맡을 수 있는지 시험한다."""

import asyncio
from dataclasses import replace

import pytest

from app.contracts import CalendarSnapshot, Event, TimeWindow
from app.contracts.proactivity import StaleProblem
from app.proactivity.reasoning import Proposals
from app.proactivity.watch import POSSIBLE_LENGTH

from .check_fakes import CheckExample
from .check_helpers import scenario_limits
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def offered(engine, name):
    """예시의 문자를 받아 만든 제안과, 그 제안을 확인할 Runtime의 원본."""
    scene = CheckExample(name)
    source = scene.basis.source
    event = Event(
        scope=scene.scope,
        event_type="notification_received",
        payload=source.facts.model_dump(mode="json"),
        **source.model_dump(exclude={"facts"}),
    )
    snapshot = None
    if starts := source.facts.starts_at:
        snapshot = CalendarSnapshot(
            account_id=scene.account.account_id,
            synced_at=scene.now(),
            period=TimeWindow(start=starts, end=starts + POSSIBLE_LENGTH),
            events=tuple(scene.resources.events.values()),
        )
    # 대역이 저장한 예시 제안을 쓰지 않도록 다른 소유자로 저장한 뒤 근거만 바꾼다.
    runtime = stored(engine, CheckExample(name))
    service = Proposals(runtime.store, now=scene.now)
    proposal = asyncio.run(service.evaluate(event, snapshot))
    runtime = replace(
        runtime,
        evidence=service,
        resources=scene.resources,
        calendar=scene.resources,
        limits=scenario_limits(scene),
        now=scene.now,
    )
    return scene, runtime, proposal


@pytest.mark.parametrize("name", ["dental", "checkup"])
def test_the_runtime_accepts_what_proactivity_offered(engine, name, monkeypatch):
    if name == "checkup":
        monkeypatch.setattr("app.proactivity.reasoning.ask", _mine)
    scene, runtime, proposal = offered(engine, name)
    pid = proposal.proposal_id

    async def scenario():
        basis = await runtime.inspect(scene.scope, pid)
        assert basis.can_start(scene.now())
        assert basis.source == scene.basis.source and basis.conflict == scene.basis.conflict
        assert basis.reference_until == scene.basis.reference_until
        for expected in ("held", "already_held"):
            assert await runtime.hold(scene.scope, pid, basis.problem_ref, "accepted") == expected
        # 맡은 뒤에도 원래 실행은 다시 검사할 수 있고, 새로 시작할 수는 없다.
        held = await runtime.inspect(scene.scope, pid)
        assert held == basis.model_copy(update={"hold_state": "accepted"})
        assert not held.can_start(scene.now())
        assert await asyncio.to_thread(runtime.store.resolve_proposal, scene.scope, pid)
        with pytest.raises(StaleProblem):
            await runtime.inspect(scene.scope, pid)

    asyncio.run(scenario())
    scene.assert_read_only()


async def _mine(model, schema, messages, sleep, *, role):
    return schema(steering=False, mine="yes", minutes=None, events=[])
