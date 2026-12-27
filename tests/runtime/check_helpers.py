"""저장된 제안 한 건과 가상 전화·일정·알림을 연결하는 시험 구성."""

from dataclasses import replace

from app.contracts import TimeWindow
from app.contracts.proactivity import HandoffKey
from app.proactivity.watch import POSSIBLE_LENGTH
from app.runtime.check_delivery import DeliveryProviders

from .run_helpers import until
from .test_check_delivery import _handoff
from .test_check_execution import enable_execution
from .test_proposal_checks import limits_for
from .test_proposal_source import stored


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
        delivery=DeliveryProviders.with_store(handoff=_handoff(scene), store=source.store),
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
