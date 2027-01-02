"""읽기 요청을 모델의 제안과 서버가 제공한 후보에 대조한다. 도구를 실행하지 않는다."""

import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, create_model

from app.contracts import Task
from app.contracts.interfaces import Arguments

from .read_review import ReadCause

if TYPE_CHECKING:
    from .read_loop import ReadGoal

Match = Literal["required", "allowed", "denied", "ask"]
# 서버가 제안된 항목과 명시된 누락을 합쳐도 설명되지 않는 요청이 있는지 별도로 확인한다.
Coverage = Callable[[Task, tuple[str, ...]], Literal["complete", "unsupported", "unclear"]]


@dataclass(frozen=True)
class ReadValue:
    """검증자가 확인한 표시 문구와 후속 조회용 코드. 둘을 서로 대신 쓰지 않는다."""

    message: str
    value: str


@dataclass(frozen=True)
class ReadInput:
    """지정한 선행 항목의 검증된 코드만 이 도구 인자에 사용할 수 있다."""

    source: str
    argument: str
    allowed: tuple[str, ...]


@dataclass(frozen=True)
class ReadCondition:
    """기능이 등록한 코드만 비교한다. 누락·새 코드·표시 문구는 거짓의 근거가 아니다."""

    source: str
    true_codes: tuple[str, ...]
    false_codes: tuple[str, ...]

    def evaluate(self, code: str | None) -> Literal["true", "false", "unknown"]:
        if code in self.true_codes:
            return "true"
        if code in self.false_codes:
            return "false"
        return "unknown"


@dataclass(frozen=True)
class ReadRoute:
    """기능이 등록한 다른 읽기 경로. 원 목표의 입력 연결·조건·결과 검증을 유지한다."""

    method: str
    tool: str
    arguments: Arguments
    allowed: Callable[[Task], bool]

    def permits(self, task: Task) -> bool:
        try:
            return self.allowed(task.model_copy(deep=True)) is True
        except Exception:
            return False


@dataclass(frozen=True)
class ReadOption:
    """description만 모델에 공개한다. 실행 인자와 검증 함수는 서버에 남긴다."""

    description: str
    goal: "ReadGoal"
    match: Callable[[Task, str], Match]
    # 업무 내부의 등록 키와 사용자가 지정한 선후 관계다. 제안 순서와 무관하다.
    key: str = ""
    after: tuple[str, ...] = ()
    inputs: tuple[ReadInput, ...] = ()
    # 병행을 허용한 조회에만 서로 구분되는 자원 이름을 붙인다.
    resource: str | None = None
    # 변경 가능한 근거라면 원본과 사용 제한이 바뀔 때마다 증가해야 한다.
    revision: Callable[[], int] | None = None
    when: ReadCondition | None = None
    # 같은 요청·허용 범위에서 다른 조회 방법이 있는 원인만 서버가 등록한다.
    replan_on: tuple[ReadCause, ...] = ()
    # 해당 원인 모두에 허용된 다른 조회 방법의 공개 이름. 비어 있으면 판단까지만 한다.
    alternative_methods: tuple[str | ReadRoute, ...] = ()

    def snapshot(self) -> "ReadOption":
        """대기 중 등록자가 원 인자 사전을 바꿔도 같은 계획의 조회 대상을 유지한다."""
        if not isinstance(self.alternative_methods, tuple):
            raise ValueError("대안 방법을 고정해 등록하세요.")
        methods = tuple(
            replace(route, arguments=deepcopy(route.arguments))
            if isinstance(route, ReadRoute)
            else route
            for route in self.alternative_methods
        )
        return replace(self, goal=replace(self.goal), alternative_methods=methods)

    def methods_for(self, task: Task) -> tuple[str, ...]:
        return tuple(
            route.method if isinstance(route, ReadRoute) else route
            for route in self.alternative_methods
            if isinstance(route, str) or route.permits(task)
        )

    @property
    def requires(self) -> tuple[str, ...]:
        sources = [*self.after, *(link.source for link in self.inputs)]
        if self.when is not None:
            sources.append(self.when.source)
        return tuple(dict.fromkeys(sources))


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(pattern=r"\S")
    choices: list[str]
    remainder: Literal["none", "unsupported", "unclear"]


class ReadPlan(BaseModel):
    """요청을 구분하고 공개된 조회 이름만 그대로 고른다."""

    model_config = ConfigDict(extra="forbid", strict=True)
    parts: list[Part] = Field(min_length=1)


def plan_tool(options: Sequence[ReadOption]) -> type[ReadPlan]:
    """제공자에게도 해당 요청에서 허용한 이름의 목록을 스키마로 전달한다."""
    return tool_for_labels(tuple(option.description for option in options))


def tool_for_labels(names: tuple[str, ...]) -> type[ReadPlan]:
    choice = Literal[*names]
    part = create_model("ReadPart", __base__=Part, choices=(list[choice], ...))
    return create_model(
        "ReadPlan",
        __base__=ReadPlan,
        parts=(list[part], Field(min_length=1)),
        __doc__=ReadPlan.__doc__,
    )


class InvalidProposal(ValueError):
    """정상적으로 수신했으나 다시 계획해야 하는 모델 제안."""


class NeedsChoice(ValueError):
    """모델이 결정할 수 없는 범위. 서버에서 확인한 선택지만 제시한다."""


RULES = """ReadPlan을 한 번만 제출한다. request에서 요청한 조회 결과를 모두 구분한다.
각 parts.text는 요청의 연속된 원문이다. 공백까지 합치면 request 전체가 순서대로 복원되어야 한다.
같은 대상에 관한 질문은 원문 전체를 한 구간에 넣는다. 표현이 달라도 뜻으로 판단한다.
choices에는 options에 있는 이름만 정확히 복사한다. 번호를 쓰지 않는다. 요청 순서를 지킨다.
같은 자료의 제목과 본문처럼 결과가 여럿일 수 있다. 예시·인용·부정한 대상을 선택하지 않는다.
추가 요청이 없으면 remainder는 none, 독립적인 미지원 요청은 unsupported다.
다른 조회의 결과가 필요한 경우 선행 조회와 후속 조회를 모두 포함한다. 인자는 추측하지 않는다.
{condition_rule}
업무의 변경·승인이나 어떤 결과의 달성도 선언하지 않는다."""


def plan_messages(task: Task, options: Sequence[ReadOption], *, repair: bool = False):
    rule = "범위가 모호하거나 constraints와 충돌하거나 조건에 따라 실행 여부가 달라지면 unclear다."
    if any(option.when is not None for option in options):
        rule = (
            "후보에 명시된 조건과 요청이 일치하면 조건 확인에 필요한 조회와 요청한 모든 분기를 "
            "포함한다. 조건의 결과는 추측하지 않는다. 범위가 모호하거나 constraints와 충돌하거나 "
            "지원하지 않는 조건이 있으면 unclear다."
        )
    payload = {
        "request": task.goal,
        "constraints": task.constraints,
        "options": [candidate.description for candidate in options],
    }
    rules = RULES.format(condition_rule=rule)
    if repair:
        rules += (
            "\n이전 계획을 사용할 수 없습니다. 원문 전체를 text 하나로 복사하고 "
            "요청한 항목의 정확한 이름을 다시 고르세요. 모호하면 unclear로 답하세요."
        )
    return [
        SystemMessage(rules),
        HumanMessage(json.dumps(payload, ensure_ascii=False)),
    ]


@dataclass(frozen=True)
class Selection:
    # 번호는 한 판단에서 제공한 후보 순서에만 유효하다. None은 미지원 목표다.
    number: int | None
    missing: bool = False


def matches(task: Task, options: Sequence[ReadOption], text: str) -> dict[int, Match]:
    result = {}
    for number, option in enumerate(options, 1):
        verdict = option.match(task.model_copy(deep=True), text)
        if verdict not in ("required", "allowed", "denied", "ask"):
            raise ValueError("조회 범위를 대조할 수 없습니다.")
        result[number] = verdict
    return result


def select(
    task: Task,
    options: Sequence[ReadOption],
    plan: ReadPlan,
    coverage: Coverage,
    *,
    confirmed: bool = False,
) -> tuple[Selection, ...]:
    """원문을 일부만 반영한 제안이나 범위를 넓힌 제안으로 조회를 시작하지 않는다."""
    if "".join(p.text for p in plan.parts) != task.goal:
        raise InvalidProposal("요청 구간이 원문과 다릅니다.")

    names = {opt.description: i for i, opt in enumerate(options, 1)}
    whole = matches(task, options, task.goal)
    if not confirmed and "ask" in whole.values():
        raise NeedsChoice
    selections: list[Selection] = []
    seen: set[int] = set()
    required = {n for n, value in whole.items() if value == "required"}
    for part in plan.parts:
        if part.remainder == "unclear" or (not part.choices and part.remainder == "none"):
            raise NeedsChoice
        local = whole if part.text == task.goal else matches(task, options, part.text)
        if not confirmed and "ask" in local.values():
            raise NeedsChoice
        required.update(n for n, value in local.items() if value == "required")
        for name in part.choices:
            number = names.get(name)
            if not number or whole[number] == "denied" or local[number] == "denied":
                raise InvalidProposal("요청과 조회 후보가 일치하지 않습니다.")
            if number not in seen:
                selections.append(Selection(number))
                seen.add(number)
        if part.remainder == "unsupported":
            selections.append(Selection(None))

    # 명시된 항목을 모델이 누락해도 성공이나 실행 허가로 간주하지 않는다.
    selections.extend(Selection(n, missing=True) for n in sorted(required - seen))
    labels = tuple(options[s.number - 1].description for s in selections if s.number is not None)
    verdict = coverage(task.model_copy(deep=True), labels)
    if verdict not in ("complete", "unsupported"):
        raise ValueError("요청 전체의 범위를 확인할 수 없습니다.")
    if verdict == "unsupported" and Selection(None) not in selections:
        selections.append(Selection(None))
    return tuple(selections)
