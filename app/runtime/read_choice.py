"""잘못된 모델 제안과 무관하게 원 업무에서 허용한 조회만 사용자에게 제시한다."""

from collections.abc import Sequence
from dataclasses import dataclass

from app.contracts import Clarification, Task

from .clarification import QuestionInput
from .read_plan import Coverage, Part, ReadOption, ReadPlan, matches, select


@dataclass(frozen=True)
class ReadChoice:
    question: Clarification
    # 질문의 각 선택지와 같은 순서다. 원 Runtime만 보유한다.
    plans: tuple[ReadPlan, ...]


def choices_for(task: Task, options: Sequence[ReadOption], coverage: Coverage) -> ReadChoice | None:
    scope = matches(task, options, task.goal)
    required = {n for n, match in scope.items() if match == "required"}
    possible = [n for n, match in scope.items() if match == "ask"]
    if not possible and not required:
        possible = [n for n, match in scope.items() if match == "allowed"]
    keys = {opt.key: n for n, opt in enumerate(options, 1) if opt.key}
    choices = {}
    for candidate in possible or [None]:
        group = required | ({candidate} if candidate else set())
        pending = list(group)
        while pending:
            for key in options[pending.pop() - 1].requires:
                if keys[key] not in group:
                    group.add(keys[key])
                    pending.append(keys[key])
        if not group or any(scope[n] == "denied" for n in group):
            continue
        names = [options[n - 1].description for n in sorted(group)]
        label = " · ".join(names)
        if len(label) > 160 or label == "조회하지 않기":
            return None
        plan = ReadPlan(parts=[Part(text=task.goal, choices=names, remainder="none")])
        try:
            selected = select(task, options, plan, coverage, confirmed=True)
        except ValueError:
            continue
        if any(item.number is None or item.missing for item in selected):
            continue
        if label in choices and choices[label] != plan:
            return None
        choices[label] = plan
    if not 1 <= len(choices) <= 7:
        return None
    question = QuestionInput(
        question="어떤 항목을 조회할까요? 선택한 범위만 확인할게요.",
        options=[*choices, "조회하지 않기"],
    ).prepare()
    return ReadChoice(question, tuple(choices.values()))
