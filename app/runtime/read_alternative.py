"""허용된 미달 항목을 공개 이름으로 제시하고 모델의 선택만 원 판단에 연결한다."""

import json
from dataclasses import dataclass
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, create_model

from .read_decision import Basis
from .read_review import ReadCause


@dataclass(frozen=True)
class AlternativeTarget:
    ref: str
    goal: str
    cause: ReadCause
    methods: tuple[str, ...]


@dataclass(frozen=True)
class AlternativeStep:
    ref: str
    method: str


@dataclass(frozen=True)
class AlternativeProposal:
    """원 Runtime이 검증할 제안. 실행 인자·실행권·조회 결과가 없다."""

    basis: Basis
    steps: tuple[AlternativeStep, ...]


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goal: str
    method: str | None


class AlternativePlan(BaseModel):
    """각 미달 목표에 허용된 새 조회 방법 하나를 고르거나 null로 보류한다."""

    model_config = ConfigDict(extra="forbid", strict=True)
    choices: list[Choice] = Field(min_length=1)


@dataclass(frozen=True)
class AlternativeRequest:
    basis: Basis
    targets: tuple[AlternativeTarget, ...]

    def messages(self):
        # 원문에는 이미 달성했거나 범위에서 제외된 다른 목표도 있다.
        public = [
            {"goal": t.goal, "cause": t.cause.value, "methods": t.methods} for t in self.targets
        ]
        return [
            SystemMessage(
                "AlternativePlan을 한 번만 제출한다. 각 goal을 빠짐없이 한 번씩 그대로 쓴다. "
                "no_match는 조건에 맞는 결과 없음, read_failed는 조회 실패, "
                "insufficient_evidence는 근거 부족이다. 해당 goal의 methods 중 "
                "실패 원인을 보완할 새 근거를 얻을 수 있는 방법 하나를 그대로 고른다. "
                "적합한 방법이 없으면 method를 null로 둔다. 직접 실행하거나 결과를 추측하지 않는다."
            ),
            HumanMessage(json.dumps({"targets": public}, ensure_ascii=False)),
        ]

    def schema(self) -> type[AlternativePlan]:
        goals = tuple(t.goal for t in self.targets)
        methods = tuple(dict.fromkeys(name for t in self.targets for name in t.methods))
        choice = create_model(
            "AlternativeChoice",
            __base__=Choice,
            goal=(Literal[*goals], ...),
            method=(Literal[*methods] | None, ...),
        )
        return create_model(
            "AlternativePlan",
            __base__=AlternativePlan,
            choices=(list[choice], Field(min_length=len(goals), max_length=len(goals))),
            __doc__=AlternativePlan.__doc__,
        )

    def resolve(self, args: dict) -> AlternativeProposal | None:
        # 업체가 스키마를 강제하지 않아도 목표와 방법의 쌍을 서버에서 다시 대조한다.
        plan = AlternativePlan.model_validate(args)
        choices = {c.goal: c.method for c in plan.choices}
        if len(choices) != len(plan.choices) or choices.keys() != {t.goal for t in self.targets}:
            raise ValueError("대안의 대상이 다르거나 중복됐습니다.")
        steps = []
        for target in self.targets:
            method = choices[target.goal]
            if method is None:
                continue
            if method not in target.methods:
                raise ValueError("이 목표에 허용하지 않은 조회 방법입니다.")
            steps.append(AlternativeStep(target.ref, method))
        return AlternativeProposal(self.basis, tuple(steps)) if steps else None
