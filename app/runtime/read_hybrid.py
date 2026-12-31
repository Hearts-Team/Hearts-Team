"""Playground 7c의 첫 계획과 조건부 후속 계획. 실행권은 원 조회 그래프에 남는다."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, create_model

from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole
from app.core.plan_limits import RunLimits, Snapshot
from app.core.plan_routing import (
    POLICY_VERSION,
    Evidence,
    Execution,
    Origin,
    PlanCall,
    Position,
    Registration,
    Review,
)
from app.core.plan_transport import PlanBinding, PlanBlocked
from app.core.pricing import PRICES

from .read_alternative import AlternativeProposal, AlternativeRequest
from .read_plan import (
    InvalidProposal,
    NeedsChoice,
    ReadPlan,
    ReadRoute,
    matches,
    plan_messages,
    plan_tool,
    select,
    tool_for_labels,
)
from .read_review import ReadCause
from .trace import RunTrace

if TYPE_CHECKING:
    from .read_loop import _RequestAgent


class ReviewHint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: Literal["none", "dependent_constraints"]
    targets: list[str]


_HINT = """
review도 반드시 한 번 제출한다. 일반 조회는 code를 none, targets를 빈 배열로 둔다.
같은 목표에서 여러 조건을 함께 대조해야 하는 경우에만 dependent_constraints를 제안한다.
예를 들어 같은 행사의 시간과 장소를 여러 자료로 교차 확인하는 경우다.
targets에는 선택한 공개 이름 중 서로 다른 두 개 이상을 options 순서대로 쓴다.
미지원 또는 모호한 부분이 있다면 제안하지 않는다."""

# HTTP 최종 본문의 바이트 수를 입력 토큰의 보수적인 상한으로 사용한다.
_INPUT = 32768
_OUTPUT = 2048


def _register(first: bool) -> Registration:
    version = 2 if first else 1
    return Registration(
        purpose="initial_read" if first else "dependent_plan",
        role=ModelRole.AGENT if first else ModelRole.REASON,
        model_id=LUNA_MODEL_ID if first else OPENAI_MODEL_ID,
        registration_version=version,
        input_schema_version=version,
        output_schema_version=version,
        receiver_version=version,
    )


@dataclass(frozen=True)
class Initial:
    plan: ReadPlan
    targets: tuple[str, ...]
    origin: Origin
    ambiguous: bool = False


def _initial(agent: "_RequestAgent", args: dict, origin: Origin) -> Initial:
    task, options = agent.original_task, agent.options
    plan = ReadPlan.model_validate({"parts": args["parts"]})
    hint = ReviewHint.model_validate(args["review"])
    selected = {name for part in plan.parts for name in part.choices}
    targets = tuple(hint.targets)
    if hint.code == "none":
        if targets:
            raise InvalidProposal
    elif (
        len(targets) < 2
        or not set(targets) <= selected
        or tuple(o.description for o in options if o.description in targets) != targets
        or any(p.remainder != "none" for p in plan.parts)
    ):
        raise InvalidProposal
    try:
        selection = select(task, options, plan, agent.coverage)
    except NeedsChoice:
        # select는 질문할 요청에서 후보 대조보다 먼저 멈춘다. 질문을 통해 잘못된
        # 이름이나 구간을 선택지로 되살리지 않는다.
        if targets or "ask" not in matches(task, options, task.goal).values():
            raise InvalidProposal from None
        for part in plan.parts:
            local = matches(task, options, part.text)
            if any(
                o.description in part.choices and local[i] == "denied"
                for i, o in enumerate(options, 1)
            ):
                raise InvalidProposal from None
        return Initial(plan, (), origin, ambiguous=True)
    if any(item.missing for item in selection):
        raise InvalidProposal
    if targets and any(item.number is None for item in selection):
        raise InvalidProposal
    return Initial(plan, targets, origin)


def _deep_input(request: AlternativeRequest):
    # 원 응답과 관찰 본문, 이미 충족된 목표는 두 번째 판단에 전송하지 않는다.
    choices = {
        f"{t.goal} · {method}": {"goal": t.goal, "method": method}
        for t in request.targets
        for method in t.methods
    }
    if len(choices) != sum(len(t.methods) for t in request.targets):
        raise InvalidProposal
    goal = "자료가 서로 다른 " + ", ".join(t.goal for t in request.targets) + "의 확인 방법 선택"
    payload = {
        "request": goal,
        "constraints": ["각 항목에서 확정 근거를 얻을 방법을 하나씩 선택한다."],
        "options": list(choices),
    }
    messages = [
        SystemMessage(
            "ReadPlan을 한 번 제출한다. request 전체를 한 구간의 text로 복사한다. "
            "각 항목별로 options에서 하나씩 골라 전체 이름을 choices에 그대로 쓴다. "
            "모두 선택한 경우에만 remainder를 none으로 쓴다. 결과를 추측하거나 실행하지 않는다."
        ),
        HumanMessage(json.dumps(payload, ensure_ascii=False)),
    ]

    def receive(args: dict) -> AlternativeProposal:
        plan = ReadPlan.model_validate(args)
        if len(plan.parts) != 1 or plan.parts[0].text != goal or plan.parts[0].remainder != "none":
            raise InvalidProposal
        proposal = request.resolve({"choices": [choices[name] for name in plan.parts[0].choices]})
        if proposal is None:
            raise InvalidProposal
        return proposal

    return messages, tool_for_labels(tuple(choices)), receive


class HybridPlanning:
    """실행 하나에 국한한다. 계획을 채택한 뒤에만 제안의 내부 항목을 보관한다."""

    def __init__(self):
        self.origin: Origin | None = None
        self.targets: tuple[str, ...] = ()
        self.key_owner: UUID | None = None
        self.consumed = False

    def remember(self, agent: "_RequestAgent", result: Initial):
        if result.targets and not agent.model_stop and agent.plan_version == 1:
            refs = {v: k for k, v in agent.public_labels.items()}
            self.targets = tuple(refs[name] for name in result.targets)
            self.origin = result.origin

    def eligible(self, agent: "_RequestAgent", request: AlternativeRequest) -> bool:
        # 이 판단에서만 소비한다. 미달, 조회 실패, 대안이 한 가지뿐인 경우에는 승격하지 않는다.
        return (
            not self.consumed
            and self.origin is not None
            and agent.plan_version == self.origin.result_version
            and agent.budget.replans == 0
            and not agent.unconfirmed
            and set(self.targets) == agent.conflicts == {t.ref for t in request.targets}
            and all(
                c in (ReadCause.MET, ReadCause.INSUFFICIENT_EVIDENCE) for c in agent.causes.values()
            )
            and all(
                t.cause == ReadCause.INSUFFICIENT_EVIDENCE
                and len(t.methods) >= 2
                and set(t.methods)
                <= {
                    r.method
                    for r in agent.selected[t.ref].alternative_methods
                    if isinstance(r, ReadRoute)
                }
                for t in request.targets
            )
        )

    async def decide(
        self,
        agent: "_RequestAgent",
        trace: RunTrace,
        state,
        request: AlternativeRequest | None = None,
    ):
        first = request is None
        if trace.model_calls != (0 if first else 1) or self.consumed:
            raise InvalidProposal
        if first:
            messages = plan_messages(trace.task, agent.options)
            messages[0] = SystemMessage(messages[0].text + _HINT)
            schema = create_model(
                "ReadPlan",
                __base__=plan_tool(agent.options),
                review=(ReviewHint, ...),
                __doc__=ReadPlan.__doc__,
            )
            subject = trace.usage.quota_subject
            if subject and subject.kind == "key":
                self.key_owner = await asyncio.to_thread(trace.usage.quotas._person, subject.id)
        else:
            self.consumed = True
            messages, schema, receive = _deep_input(request)

        def current():
            trace.raise_if_stopped()
            if agent.budget.blocker(trace) is not None:
                return False
            if first:
                return agent.plan is None and agent._current(trace.task)
            return agent.alternative_request is request and agent._alternative_current(trace)

        if not current():
            raise PlanBlocked("stale")
        snapshot = self._snapshot(agent, trace, request)
        e = snapshot.evidence
        reg, call = e.registration, e.call
        approved = tuple(m.text for m in messages)
        result = None

        def read():
            # 원장 잠금 안에서도 실행된다. 등록 함수·I/O는 원 루프의 전송 가드에서만 수행한다.
            if (
                vars(trace).get("_read_owner") != agent.job_id
                or trace.stop_requested.is_set()
                or trace.suspended
                or trace.run_id != e.execution.run_id
                or trace.task != agent.original_task
                or trace.usage is not agent.budget.usage
                or trace.usage.routes != agent.routes
                or agent.budget.remaining() <= 0
                or trace.model_calls > agent.max_model_calls
                or trace.tool_calls >= agent.max_tool_calls
                or agent.plan_version != (0 if first else 1)
                or agent.alternative_request is not request
                or (request and (agent.finished is None or agent.finished.basis != request.basis))
            ):
                return None
            return snapshot

        def accept(received, attempt_id, reply):
            nonlocal result
            candidate = reply.tool_calls[0]
            key = candidate["id"]
            if (
                received != call
                or result is not None
                or key in agent.plan_ids
                or key in agent.seen_ids
                or read() is None
                or not current()
            ):
                return False
            if first:
                origin = Origin(
                    call=call, attempt_id=str(attempt_id), result_version=1, registration=reg
                )
                result = _initial(agent, candidate["args"], origin)
            else:
                result = receive(candidate["args"])
            agent.plan_ids.add(key)
            return True

        binding = PlanBinding(
            request={
                "schema": "feature.v1",
                "role": reg.role.value,
                "model_call_id": call.model_call_id,
                "input_ref": call.input_ref,
                "input_version": call.input_version,
                "output": "plan_candidate",
            },
            registration=reg,
            schema=schema,
            read=read,
            accept=accept,
            allow_input=lambda data, texts, body: (
                data == snapshot and texts == approved and read() is not None
            ),
        )
        agent._check_model_deadline()
        await trace.invoke_model(
            agent._reply(trace, messages, state=state, role=reg.role, bindings=binding)
        )
        agent._check_model_deadline()
        if result is None or read() is None or not current():
            raise PlanBlocked("output_blocked")
        return result

    def _snapshot(
        self, agent: "_RequestAgent", trace: RunTrace, request: AlternativeRequest | None
    ) -> Snapshot:
        first = request is None
        reg = _register(first)
        execution = Execution(
            run_id=trace.run_id,
            job_id=UUID(agent.job_id),
            generation=1,
            claim_id=uuid4(),
            kind="think",
        )
        position = Position(
            scope=hashlib.sha256(trace.task.scope.model_dump_json().encode()).hexdigest(),
            run_id=trace.run_id,
            goal=str(trace.task.task_id),
            basis_version=request.basis.run_version if request else 1,
            decision_slot=reg.purpose,
        )
        call = PlanCall(
            position=position, model_call_id=str(uuid4()), input_ref=str(uuid4()), input_version=1
        )
        deadline = agent.budget.deadline
        details = {}
        if request:
            if (
                request.basis.job_id != agent.job_id
                or request.basis.generation != execution.generation
            ):
                raise InvalidProposal
            details = dict(
                current_origin=self.origin,
                review_state="ready",
                review=Review(
                    origin=self.origin,
                    destination=position,
                    code="dependent_constraints",
                    targets=self.targets,
                ),
                unresolved=frozenset(agent.conflicts),
            )
        routes = agent.routes
        evidence = Evidence(
            policy_version=POLICY_VERSION,
            purpose=reg.purpose,
            call=call,
            execution=execution,
            current_execution=execution,
            current_position=position,
            deadline=deadline,
            registration_state="confirmed",
            registration=reg,
            authorized=True,
            input_allowed=True,
            provider_allowed=routes.uses_openai(reg.role)
            and routes.select(reg.role) == reg.model_id,
            capacity_available=trace.model_calls < agent.max_model_calls,
            cost_available=trace.usage.quotas.plan_path is not None,
            escalation_available=not first and agent.budget.replans == 1,
            slot="free",
            need="first_plan" if first else "deep_plan",
            **details,
        )
        # 한도는 최초부터 동일하다. 개별 판단에서는 원장이 기존 일·실행·개인 잔액과
        # 실제 전송 횟수를 같은 거래에서 다시 대조한다. 일반 대안과 심층 판단은 배타적이다.
        limits = RunLimits(
            expires_at=deadline,
            calls=min(2, agent.max_model_calls),
            other_calls=0,
            deep=1,
            other_deep=0,
            tokens=2 * (_INPUT + _OUTPUT),
            other_tokens=0,
            cost_nano=sum(
                PRICES["openai", model].reserve(_INPUT, _OUTPUT)
                for model in (LUNA_MODEL_ID, OPENAI_MODEL_ID)
            ),
            runtime_allowed=agent.budget.blocker(trace) is None,
        )
        return Snapshot(
            evidence=evidence,
            limits=limits,
            input_tokens=_INPUT,
            output_tokens=_OUTPUT,
            key_owner=self.key_owner,
        )
