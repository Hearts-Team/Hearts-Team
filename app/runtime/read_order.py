"""서버가 등록한 선행 관계를 검사하고 한 실행 안에서 준비된 조회만 시작한다."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter
from typing import Literal

from app.contracts.interfaces import ToolSpec

from .read_plan import ReadCondition, ReadInput, ReadOption, ReadRoute
from .read_review import REPLANNABLE, ReadCause
from .steps import validate_arguments


def _name(value: str) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def _validate_condition(condition: ReadCondition) -> None:
    if not isinstance(condition, ReadCondition) or not _name(condition.source):
        raise ValueError("조건의 근거가 되는 조회를 지정하세요.")
    codes = set()
    for group in (condition.true_codes, condition.false_codes):
        if not isinstance(group, tuple) or not group:
            raise ValueError("참과 거짓에 해당하는 코드를 각각 등록하세요.")
        for code in group:
            if not _name(code) or code in codes:
                raise ValueError("조건 코드는 비어 있거나 중복될 수 없습니다.")
            codes.add(code)


def validate_options(options: Sequence[ReadOption], specs: Mapping[str, ToolSpec]) -> None:
    """제안과 관계없이 등록 자체가 모호한 경우 모델을 호출하지 않는다."""
    if any(o.key != "" and not _name(o.key) for o in options):
        raise ValueError("잘못된 선행 조회 키입니다.")
    keys = {o.key for o in options if o.key}
    if len(keys) != sum(o.key != "" for o in options) or not all(map(_name, keys)):
        raise ValueError("선행 조회 키가 비었거나 중복됩니다.")
    graph = TopologicalSorter()
    for option in options:
        if not isinstance(option.replan_on, tuple) or any(
            not isinstance(cause, ReadCause) or cause not in REPLANNABLE
            for cause in option.replan_on
        ):
            raise ValueError("대안 조회를 검토할 수 있는 원인만 등록하세요.")
        methods = tuple(
            route.method if isinstance(route, ReadRoute) else route
            for route in option.alternative_methods
        )
        if (
            not all(map(_name, methods))
            or len(methods) != len(set(methods))
            or option.description in methods
            or (methods and not option.replan_on)
        ):
            raise ValueError("대안 검토가 허용된 조회에 서로 다른 공개 방법을 등록하세요.")
        if option.resource is not None and not _name(option.resource):
            raise ValueError("조회 자원을 식별할 수 없습니다.")
        if (
            not isinstance(option.inputs, tuple)
            or not isinstance(option.after, tuple)
            or not all(_name(key) for key in option.after)
            or not all(isinstance(link, ReadInput) and _name(link.source) for link in option.inputs)
        ):
            raise ValueError("고정된 선행 관계가 필요합니다.")
        if option.when is not None:
            _validate_condition(option.when)
        if any(key not in keys for key in option.requires):
            raise ValueError("등록되지 않은 선행 조회입니다.")
        if option.key:
            graph.add(option.key, *option.requires)
        _validate_read(option.goal.tool, option.goal.arguments, option.inputs, specs)
        for route in option.alternative_methods:
            if isinstance(route, ReadRoute):
                _validate_read(route.tool, route.arguments, option.inputs, specs)
                if (
                    not callable(route.allowed)
                    or specs[route.tool].stepper
                    or specs[option.goal.tool].stepper
                ):
                    raise ValueError("권한을 확인할 수 있는 일반 조회만 대안으로 등록하세요.")
    try:
        graph.prepare()
    except CycleError:
        raise ValueError("조회 목표의 선행 관계가 순환합니다.") from None


def _validate_read(name, arguments, inputs, specs):
    if not _name(name) or name not in specs or specs[name].needs_approval:
        raise ValueError("등록된 읽기 도구만 조회할 수 있습니다.")
    tool = specs[name].tool
    args = dict(arguments)
    for link in inputs:
        if (
            not _name(link.argument)
            or link.argument in args
            or not isinstance(link.allowed, tuple)
            or not link.allowed
            or not all(map(_name, link.allowed))
        ):
            raise ValueError("선행 결과 인자와 허용 범위를 확인하세요.")
        args[link.argument] = link.allowed[0]
    if not args.keys() <= tool.tool_call_schema.model_fields.keys():
        raise ValueError("조회 후보에 허용되지 않은 인자가 있습니다.")
    # 등록 형식은 대표 허용값으로 검사하고, 실제 조합을 실행 직전에 다시 검사한다.
    validate_arguments(tool, args)


@dataclass(frozen=True)
class ReadStep:
    """현재 Run 안에서만 유효한 호출과 필요한 사실 참조. 외부 송신 권한은 없다."""

    call_id: str
    refs: tuple[str, ...]
    requires: tuple[str, ...]
    resource: str | None
    missing_source: bool
    # 컴파일한 조건의 source는 등록 키 대신 현재 Run 안의 항목 참조다.
    when: ReadCondition | None

    def readiness(
        self,
        verified: Mapping[str, str],
        values: Mapping[str, str],
        unavailable: Mapping[str, str],
        excluded: Mapping[str, str],
    ) -> Literal["wait", "ready", "blocked", "unknown", "excluded"]:
        # 조건 판정에는 조건의 출처만 필요하다. 다른 입력의 실패가 거짓을 가리지 않게 한다.
        if self.when is not None:
            source = self.when.source
            if source in unavailable or source in excluded:
                return "blocked"
            if source not in verified:
                return "wait"
            verdict = self.when.evaluate(values.get(source))
            if verdict == "unknown":
                return "unknown"
            if verdict == "false":
                return "excluded"
        # 자체 조건이 없는 필수 후속까지 성공한 것으로 바꾸지 않는다.
        if self.missing_source or any(r in unavailable or r in excluded for r in self.requires):
            return "blocked"
        return "ready" if all(r in verified for r in self.requires) else "wait"


def compile_steps(
    groups: Mapping[str, tuple[str, ...]],
    selected: Mapping[str, ReadOption],
    specs: Mapping[str, ToolSpec],
) -> tuple[ReadStep, ...]:
    by_key = {o.key: ref for ref, o in selected.items() if o.key}
    result = []
    for call_id, refs in groups.items():
        option = selected[refs[0]]
        # 같은 조회의 일부 항목만 먼저 실행하면 나중에 선행 조건을 우회할 수 있다.
        if any(
            set(selected[r].requires) != set(option.requires)
            or selected[r].resource != option.resource
            or selected[r].inputs != option.inputs
            or selected[r].when != option.when
            for r in refs[1:]
        ):
            raise ValueError("같은 조회 항목의 실행 조건이 다릅니다.")
        needed = tuple(by_key[key] for key in option.requires if key in by_key)
        when = None
        if option.when is not None and option.when.source in by_key:
            when = replace(option.when, source=by_key[option.when.source])
        # 단계형 도구는 하나의 RunTrace 세션을 쓰므로 항상 단독으로 처리한다.
        resource = None if specs[option.goal.tool].stepper else option.resource
        result.append(
            ReadStep(call_id, refs, needed, resource, len(needed) != len(option.requires), when)
        )
    return tuple(result)


async def schedule(
    steps: tuple[ReadStep, ...],
    resolve: Callable[[ReadStep], Literal["wait", "ready", "closed"]],
    execute: Callable[[ReadStep], Awaitable[None]],
) -> None:
    """한 조회가 끝날 때마다 의존 관계를 다시 본다. 전체 묶음의 완료를 기다리지 않는다."""
    waiting = dict.fromkeys(steps)
    active: dict[asyncio.Task, ReadStep] = {}
    async with asyncio.TaskGroup() as tasks:
        while waiting or active:
            count = len(waiting)
            for step in tuple(waiting):
                action = resolve(step)
                if action == "closed":
                    del waiting[step]
                    continue
                if action == "wait":
                    continue
                if any(
                    other.resource is None or step.resource in (None, other.resource)
                    for other in active.values()
                ):
                    continue
                del waiting[step]
                active[tasks.create_task(execute(step))] = step
            if active:
                done, _ = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    del active[task]
                    task.result()
            elif waiting and len(waiting) == count:
                raise ValueError("진행할 수 없는 조회 순서입니다.")
