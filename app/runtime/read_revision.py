"""원 Runtime에서 제안을 등록된 읽기 경로와 대조한다. 여기서는 조회를 실행하지 않는다."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.contracts import Task

from .read_alternative import AlternativeProposal, AlternativeRequest
from .read_decision import Basis
from .read_order import ReadStep
from .read_plan import ReadOption, ReadRoute
from .read_review import ReadCause, ReplanReview


@dataclass(frozen=True)
class ReadRevision:
    """적용한 변경과 유지한 사실의 실행 내부 참조. 작업을 다시 시작할 수 있는 권한은 없다."""

    basis: Basis
    replaced: tuple[str, ...]
    resumed: tuple[str, ...]
    reused: tuple[str, ...]


def resolve_routes(
    task: Task,
    request: AlternativeRequest,
    proposal: AlternativeProposal,
    review: ReplanReview,
    selected: Mapping[str, ReadOption],
    causes: Mapping[str, ReadCause],
) -> dict[str, ReadRoute]:
    """문자열 방법만 있는 기존 제안은 보관만 한다. 일부만 실행 가능한 혼합 제안은 거절한다."""
    if (
        review.action != "replan"
        or review.basis != request.basis
        or proposal.basis != request.basis
        or not proposal.steps
    ):
        raise ValueError("대안의 판단 위치가 다릅니다.")
    targets = {t.ref: t for t in request.targets}
    routes = {}
    seen = set()
    for step in proposal.steps:
        target = targets.get(step.ref)
        option = selected.get(step.ref)
        if (
            target is None
            or option is None
            or step.ref in seen
            or step.ref not in review.targets
            or option.description != target.goal
            or causes.get(step.ref) != target.cause
            or target.cause not in option.replan_on
            or step.method not in target.methods
            or option.methods_for(task) != target.methods
        ):
            raise ValueError("대안의 범위가 바뀌었습니다.")
        seen.add(step.ref)
        for route in option.alternative_methods:
            if isinstance(route, ReadRoute) and route.method == step.method:
                routes[step.ref] = route
    if routes and len(routes) != len(seen):
        raise ValueError("계획 전체의 조회 경로가 필요합니다.")
    return routes


def pending_descendants(
    steps: Sequence[ReadStep],
    replaced: set[str],
    verified: set[str],
    issued: set[str],
    causes: Mapping[str, ReadCause],
) -> set[str]:
    """새 사실을 기다리던 미실행 후속만 다시 판정한다. 생략·독립 실패는 그대로 둔다."""
    affected = set(replaced)
    while True:
        added = {
            ref
            for step in steps
            if (
                # 거짓인 조건은 나머지 입력이 누락됐어도 정상 생략으로 판정한다.
                (step.when is not None and step.when.source in affected)
                or (
                    not step.missing_source
                    and affected.intersection(step.requires)
                    and all(parent in verified or parent in affected for parent in step.requires)
                )
            )
            for ref in step.refs
            if ref not in issued
            and ref not in affected
            and causes.get(ref) in (ReadCause.PREREQUISITE, ReadCause.CONDITION_UNKNOWN)
        }
        if not added:
            return affected - replaced
        affected.update(added)
