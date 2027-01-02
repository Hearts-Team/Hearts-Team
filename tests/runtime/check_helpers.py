"""저장된 제안 한 건과 가상 전화·일정·알림을 연결하는 시험 구성."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

from app.contracts import TimeWindow
from app.contracts.proactivity import HandoffKey
from app.proactivity.watch import POSSIBLE_LENGTH
from app.runtime.check_delivery import DeliveryProviders
from mocks.check_fixtures import enable_execution, limits_for
from mocks.proactivity import FakeNotificationHandoff

from .run_helpers import call, script, until
from .test_proposal_checks import proposal
from .test_proposal_source import stored


def prepare(*replies, runs=1):
    """각 실행에서 대상과 빈 시간을 함께 읽은 뒤 승인안을 제시한다."""
    steps = ([call("inspect_booking", "target"), call("check_availability", "free")], [proposal()])
    return script(*(steps * runs), *replies)


def lose_phone_reply(monkeypatch, scene, error):
    """발신은 완료하고 응답만 잃는다. 실제 전송과 복구 조회를 따로 센다."""
    invoke = scene.phone.invoke

    async def lost(action, *, gate):
        await invoke(action, gate=gate)
        raise error("lost response")

    send = AsyncMock(wraps=lost)
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "invoke", send)
    monkeypatch.setattr(scene.phone, "recover", recover)
    return send, recover


def delivery_for(scene, *, store=None):
    service = FakeNotificationHandoff(now=scene.now, lookup_until=scene.now() + timedelta(hours=3))
    service.submit = AsyncMock(wraps=service.submit)
    service.lookup = AsyncMock(wraps=service.lookup)
    if store is not None:
        return DeliveryProviders.with_store(handoff=service, store=store)
    return DeliveryProviders(handoff=service, resolve=AsyncMock())


def scenario_limits(scene):
    # 문자에는 시작만 있다. 원본 일정의 존재 여부와 무관하게 접수 전에 조회 한도를 고정한다.
    limits = limits_for(scene)
    if scene.basis.conflict:
        start = scene.basis.source.facts.starts_at
        period = TimeWindow(start=start, end=start + POSSIBLE_LENGTH)
        return limits.model_copy(update={"original_period": period})
    return limits


def scenario_options(engine, scene, *, report=None):
    source = replace(stored(engine, scene), limits=scenario_limits(scene))
    return dict(
        source=source,
        execution=enable_execution(scene, report=report),
        limits=source.limits,
        delivery=delivery_for(scene, store=source.store),
    )


async def assert_handoffs(options, scene, run_id, approval_id, version):
    store = options["source"].store
    service = options["delivery"].handoff
    pid = scene.basis.proposal.proposal_id
    await until(lambda: store.get_proposal(scene.scope, pid).resolved_at is not None)
    await until(lambda: len(service.accepted) >= 2)
    assert service.accepted == [
        (scene.scope, HandoffKey(kind="approval", reference_id=approval_id)),
        (scene.scope, HandoffKey(kind="result", reference_id=run_id, result_version=version)),
    ]
    assert service.submit.await_count == 2
