"""개발용 읽기 전용 그래프. 등록한 필수 조회와 검증 함수만 한 Run에서 사용한다."""

import asyncio
import json
import weakref
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import UUID, uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError

from app.contracts import (
    Clarification,
    ClarificationAnswer,
    Task,
    TaskResult,
    TaskStatus,
    ToolOutcome,
)
from app.contracts.interfaces import Arguments, StepDriver, ToolSpec
from app.core import gateway
from app.core.bedrock_limiter import on_owner_loop
from app.core.config import MAX_MODEL_CALLS, MAX_TOOL_CALLS, ModelRoutes

from .completion import Fact
from .graph import AgentRuntime, model_failure
from .read_alternative import (
    AlternativePlan,
    AlternativeProposal,
    AlternativeRequest,
    AlternativeTarget,
)
from .read_choice import ReadChoice, choices_for
from .read_decision import Basis, Proposal, ReadSnapshot, decide
from .read_hybrid import HybridPlanning, Initial
from .read_limits import ReadBudget, ReadLimits
from .read_order import ReadStep, compile_steps, schedule, validate_options
from .read_plan import (
    Coverage,
    InvalidProposal,
    NeedsChoice,
    ReadOption,
    ReadPlan,
    ReadRoute,
    ReadValue,
    Selection,
    matches,
    plan_messages,
    plan_tool,
    select,
)
from .read_progress import Navigation, ReadProgress
from .read_review import ConflictingEvidence, NoMatch, ReadCause, ReplanReview, review_reads
from .read_revision import ReadRevision, pending_descendants, resolve_routes
from .state import AgentState
from .steps import ToolDispatcher, add_leaf, validate_arguments
from .trace import EventHandler, RunTrace

Answer = Callable[[str], str | ReadValue | NoMatch | ConflictingEvidence | None]


@dataclass(frozen=True)
class Observation:
    """실제 도착한 화면의 근거가 유지되는 동안에만 최종 결과와 대조한다."""

    current: Callable[[], bool]
    answer: Answer
    partial_answer: Answer | None = None


@dataclass(frozen=True)
class ReadGoal:
    """서버가 지정한 조회 범위 한 개. 같은 입력의 재조회가 필요 없는 자료에만 쓴다."""

    task: Task
    label: str
    tool: str
    arguments: Arguments
    # 원 도구 결과에서 요청한 항목을 검증한 경우에만 공개할 문구를 반환한다.
    answer: Answer | None = None
    # 단계형 조회의 검증 함수는 실제 관찰 시점에 해당 근거에 묶는다.
    observe: Callable[[StepDriver], Observation | None] | None = None
    # 중단 이유는 도구가 등록한 문구만 사용한다.
    notice: Callable[[str], str | ReadCause | None] | None = None
    # 같은 원 조회에서 독립적으로 검증할 결과를 구분한다.
    field: str = "result"
    partial_answer: Answer | None = None
    navigation: Navigation | None = None

    def __post_init__(self):
        object.__setattr__(self, "task", self.task.model_copy(deep=True))
        object.__setattr__(self, "arguments", deepcopy(self.arguments))


class _State(AgentState, total=False):
    snapshot: ReadSnapshot
    proposal: Proposal


class _DecisionInput(TypedDict):
    snapshot: ReadSnapshot


@dataclass(frozen=True)
class GoalResult:
    ref: str
    label: str
    status: Fact
    message: str
    cause: ReadCause


@dataclass(frozen=True)
class ReadReport:
    result: TaskResult
    items: tuple[GoalResult, ...]
    pending: "PendingRead | None" = field(default=None, repr=False)
    review: ReplanReview = field(kw_only=True)
    alternative: AlternativeProposal | None = field(default=None, kw_only=True)
    revision: ReadRevision | None = field(default=None, kw_only=True)
    replans: int = field(default=0, kw_only=True)
    plan_version: int = field(default=0, kw_only=True)


_STOP_MESSAGES = {
    ReadCause.DEADLINE: "실행 기한이 지나 추가 조회를 중단했습니다.",
    ReadCause.LIMIT: "실행 한도에 도달해 추가 조회를 중단했습니다.",
    ReadCause.COST_UNKNOWN: "이전 호출 비용을 확인하지 못해 추가 조회를 보류했습니다.",
    ReadCause.NO_PROGRESS: "새로 확인할 수 있는 자료가 없어 탐색을 멈췄습니다.",
}


def _key(tool: str, arguments: Arguments) -> tuple[str, str]:
    # 한 실행의 메모리에서만 대조한다. 원문과 해시를 판단 입력이나 로그에 넣지 않는다.
    return tool, json.dumps(arguments, sort_keys=True, allow_nan=False)


def _decide(state: _DecisionInput) -> dict:
    return {"proposal": decide(state["snapshot"])}


def _unconfirmed(tool: str, message: ToolMessage | None, outcome: ToolOutcome | None) -> bool:
    return (
        message is None
        or message.name != tool
        or message.status != "success"
        or not isinstance(outcome, ToolOutcome)
        or outcome is ToolOutcome.UNKNOWN
    )


class _ReadAgent(AgentRuntime):
    """한 실행의 관찰과 목표만 보유한다. 기존 Run의 재개나 승인을 받지 않는다."""

    _reserve_answer_call = False
    _supports_task_plans = False  # 조회 전용 그래프는 자체 계획과 원본 검증을 사용한다.

    def __init__(
        self, model, tools, goals, routes, max_model_calls, max_tool_calls, *, extra_tools=()
    ):
        self.goals = {f"item-{i}": goal for i, goal in enumerate(goals, 1)}
        fields = {(self._identity(ref), goal.field) for ref, goal in self.goals.items()}
        if (
            not self.goals
            or len(self.goals) != len(fields)
            or any(not g.label.strip() or not g.field.strip() for g in goals)
            or {g.tool for g in goals}.union(extra_tools) != {spec.tool.name for spec in tools}
            or any(spec.needs_approval for spec in tools)
        ):
            raise ValueError("서로 구별되는 조회 목표와 해당 읽기 도구만 등록하세요.")
        self.labels = {ref: goal.label for ref, goal in self.goals.items()}
        self.public_labels: dict[str, str] = {}
        self.targets = self._group(self.goals)
        self.job_id = str(uuid4())
        self.position = 0
        self.batch: dict[str, tuple[str, ...]] = {}
        self.proposed: dict[str, tuple[str, ...]] = {}
        self.observations: dict[str, list[Observation]] = {}
        self.progress: dict[str, ReadProgress] = {}
        self.proof_checks: dict[str, list[Callable[[], bool]]] = {}
        self.seen_ids: set[str] = set()
        self.outcomes: dict[str, ToolOutcome] = {}
        self.verified: dict[str, str] = {}
        self.values: dict[str, str] = {}
        self.unavailable: dict[str, str] = {}
        self.excluded: dict[str, str] = {}
        self.facts: dict[str, Fact] = {}
        self.causes: dict[str, ReadCause] = {}
        self.unconfirmed: set[str] = set()
        self.conflicts: set[str] = set()
        self.alternatives: dict[str, tuple[ReadCause, ...]] = {}
        self.finished: ReadSnapshot | None = None
        self.model_stop: str | None = None
        self.stop_cause: ReadCause | None = None
        super().__init__(
            model,
            tools=tools,
            routes=routes,
            max_model_calls=max_model_calls,
            max_tool_calls=max_tool_calls,
        )
        for goal in goals:
            if self.specs[goal.tool].stepper is not None:
                if not callable(goal.observe) or goal.answer or goal.partial_answer:
                    raise ValueError("단계형 조회에는 관찰별 검증 함수를 등록하세요.")
            elif not callable(goal.answer) or goal.observe is not None:
                raise ValueError("일반 조회에는 결과 검증 함수를 등록하세요.")

    def _identity(self, ref: str) -> tuple:
        goal = self.goals[ref]
        return _key(goal.tool, goal.arguments)

    def _group(self, goals: dict[str, ReadGoal]) -> dict[tuple, tuple[str, ...]]:
        grouped = {}
        for ref in goals:
            key = self._identity(ref)
            grouped[key] = (*grouped.get(key, ()), ref)
        return grouped

    def _build_dispatcher(self) -> ToolDispatcher:
        return ToolDispatcher(self.specs, observer=self)

    def _recursion_limit(self) -> int:
        # 각 모델 판단과 각 조회 묶음 앞에 prepare, decide, commit이 있다.
        # 이미 끝난 호출을 제외한 뒤 남은 일반 도구도 한 건씩 처리할 수 있다.
        return (
            8 * self.max_model_calls + self.max_tool_calls * (1 + self.dispatcher.extra_steps) + 4
        )

    def _build_graph(self):
        graph = StateGraph(_State, context_schema=RunTrace)
        graph.add_node("prepare", self._prepare)
        graph.add_node("decide", _decide, input_schema=_DecisionInput)
        graph.add_node("commit", self._commit)
        # 기존 역할 선택, 전송 직전 재검사, Gateway 호출, 재시도와 사용량 집계를 유지한다.
        add_leaf(graph, "reason", self._reason)
        self._register_tools(graph)
        finish = self._register_finish(graph)
        graph.add_edge(START, "prepare")
        graph.add_edge("prepare", "decide")
        graph.add_edge("decide", "commit")
        graph.add_conditional_edges(
            "commit",
            lambda state: state["proposal"].kind,
            {"model": "reason", "read": "tools", "finish": finish},
        )
        graph.add_edge("reason", "prepare")
        return graph.compile()

    def _register_tools(self, graph):
        self.dispatcher.register(graph, "prepare")

    def _register_finish(self, graph):
        return END

    def allowed(self, call_id: str, task: Task, *, admitted: int | None = None) -> bool:
        return call_id in self.batch and self._still_allowed(task)

    def before_step(self, call_id: str, driver: StepDriver, *, execute: bool) -> None:
        if call_id not in self.progress:
            policies = {self.goals[ref].navigation for ref in self.batch[call_id]}
            if len(policies) != 1:
                raise ValueError("같은 조회의 탐색 기준이 다릅니다.")
            policy = policies.pop()
            if policy is None:
                return
            self.progress[call_id] = ReadProgress(policy)
        self.progress[call_id].before_step(driver, execute=execute)

    def reached(self, call_id: str, driver: StepDriver, *, finished: bool) -> bool:
        if progress := self.progress.get(call_id):
            progress.observe(driver)
        # 한 항목이 미확인이어도 나머지 항목의 현재 관찰을 모두 검사한다.
        refs = self.batch[call_id]
        for ref in refs:
            observe = self.goals[ref].observe
            proofs = self.observations.setdefault(ref, [])
            try:
                if observe and (proof := observe(driver)) is not None:
                    proofs.append(proof)
                proofs[:] = [p for p in proofs if p.current() is True]
            except Exception:
                proofs.clear()
        if all(self.observations[ref] for ref in refs):
            return True
        if progress:
            progress.require_remaining()
            if finished and progress.can_return():
                return False
        return finished

    async def _reason(self, state: AgentState, runtime: Runtime[RunTrace]) -> dict:
        # 고정된 독립 조회만 가능하다. 다음 선택에는 이전 조회의 원문이 필요 없다.
        messages = [
            ToolMessage(
                "조회 종료. 같은 범위를 다시 요청하지 마세요.",
                tool_call_id=msg.tool_call_id,
                name=msg.name,
                status=msg.status,
            )
            if isinstance(msg, ToolMessage)
            else msg
            for msg in state["messages"]
        ]
        update = await super()._reason({**state, "messages": messages}, runtime)
        # 모델 중단과 업무 전체 실패는 다르다. 이미 확인한 항목까지 집계한 뒤 종료한다.
        self.model_stop = update.pop("failure", None)
        if self.model_stop:
            # Gateway의 미접수·전송·비용 상태를 오류 문구로 추측하지 않는다.
            self.stop_cause = self.stop_cause or ReadCause.MODEL_STOPPED
        return update

    def completed(self, call_id: str, outcome: ToolOutcome) -> None:
        if call_id not in self.batch or call_id in self.outcomes:
            raise ValueError("원 조회와 결과가 일치하지 않습니다.")
        self.outcomes[call_id] = outcome
        self.progress.pop(call_id, None)

    def _collect(self, state: _State) -> None:
        if not self.batch:
            return
        replies = {}
        for message in reversed(state["messages"]):
            if not isinstance(message, ToolMessage):
                break
            call_id = message.tool_call_id
            if call_id in replies:
                raise ValueError("같은 조회의 결과가 두 번 도착했습니다.")
            replies[call_id] = message
        for call_id, refs in self.batch.items():
            for ref in refs:
                self._record(ref, replies.get(call_id), self.outcomes.get(call_id))
        self.batch.clear()
        self.observations.clear()
        self.outcomes.clear()

    def _answer(
        self, ref: str, text: str, outcome: ToolOutcome | None
    ) -> str | ReadValue | NoMatch | ConflictingEvidence | None:
        goal = self.goals[ref]
        if outcome not in (ToolOutcome.SUCCEEDED, ToolOutcome.PARTIAL):
            return None
        if goal.observe is None:
            verify = goal.answer if outcome is ToolOutcome.SUCCEEDED else goal.partial_answer
            return verify(text) if verify else None

        values = set()
        for proof in self.observations.get(ref, ()):
            verify = proof.answer if outcome is ToolOutcome.SUCCEEDED else proof.partial_answer
            if verify and proof.current() is True:
                values.add(verify(text))
                self.proof_checks.setdefault(ref, []).append(proof.current)
        return values.pop() if len(values) == 1 else None

    def _block(self, ref: str, cause: ReadCause, message: str, status: Fact = "missing") -> None:
        self.conflicts.discard(ref)
        self.verified.pop(ref, None)
        self.proof_checks.pop(ref, None)
        self.values.pop(ref, None)
        self.excluded.pop(ref, None)
        self.facts[ref] = status
        self.causes[ref] = cause
        self.unavailable[ref] = message

    def _record(self, ref: str, message: ToolMessage | None, outcome: ToolOutcome | None):
        goal = self.goals[ref]
        if _unconfirmed(goal.tool, message, outcome):
            self._block(ref, ReadCause.RESULT_UNKNOWN, "결과를 확인하지 못했습니다.", "unknown")
            return
        try:
            value = self._answer(ref, message.text, outcome)
        except Exception:
            self._block(
                ref, ReadCause.VALIDATION_FAILED, "조회 결과를 검증하지 못했습니다.", "unknown"
            )
            return
        if isinstance(value, ConflictingEvidence) and outcome is ToolOutcome.SUCCEEDED:
            self._block(
                ref,
                ReadCause.INSUFFICIENT_EVIDENCE,
                "자료가 서로 달라 확인하지 못했습니다.",
                "failed",
            )
            self.conflicts.add(ref)
            return
        if isinstance(value, NoMatch) and outcome is ToolOutcome.SUCCEEDED:
            self._block(ref, ReadCause.NO_MATCH, "조건에 맞는 결과가 없습니다.", "failed")
            return
        if isinstance(value, ReadValue):
            if (
                isinstance(value.value, str)
                and value.value.strip()
                and isinstance(value.message, str)
                and value.message.strip()
            ):
                self.values[ref] = value.value
                value = value.message
        if value is not None and not isinstance(value, (str, NoMatch)):
            self._block(
                ref, ReadCause.VALIDATION_FAILED, "조회 결과를 검증하지 못했습니다.", "unknown"
            )
            return
        if isinstance(value, str) and value.strip():
            self.facts[ref] = "met"
            self.causes[ref] = ReadCause.MET
            self.verified[ref] = value
            return
        notice = None
        if goal.notice and (
            outcome in (ToolOutcome.PARTIAL, ToolOutcome.FAILED)
            or (goal.observe and outcome == ToolOutcome.SUCCEEDED)
        ):
            try:
                notice = goal.notice(message.text)
            except Exception:
                notice = "조회 결과를 검증하지 못했습니다."
        if notice is ReadCause.NO_PROGRESS:
            self._block(
                ref,
                notice,
                "같은 구간이 반복돼 탐색을 멈췄습니다. 이 항목은 확인하지 못했습니다.",
                "unknown",
            )
            return
        failed = outcome is ToolOutcome.FAILED
        self._block(
            ref,
            ReadCause.READ_FAILED if failed else ReadCause.INSUFFICIENT_EVIDENCE,
            notice if isinstance(notice, str) and notice.strip() else "결과를 확인하지 못했습니다.",
            "failed" if failed else "unknown",
        )

    def _requests(self, state: _State) -> dict[str, tuple[str, ...]]:
        # 묶음을 전부 검사한 뒤에만 도구 노드로 넘긴다.
        reply = state["messages"][-1]
        if not isinstance(reply, AIMessage):
            return {}
        result = {}
        for call in reply.tool_calls:
            call_id, name, args = call.get("id"), call["name"], call["args"]
            spec = self.specs.get(name)
            if (
                not isinstance(call_id, str)
                or not call_id.strip()
                or call_id in self.seen_ids
                or call_id in result
                or spec is None
                or not args.keys() <= spec.tool.tool_call_schema.model_fields.keys()
            ):
                return {}
            try:
                validate_arguments(spec.tool, args)
                refs = self.targets.get(_key(name, args))
            except (TypeError, ValueError):
                return {}
            if refs is None or refs in result.values():
                return {}
            result[call_id] = refs
        return result

    def _snapshot(
        self, state: _State, trace: RunTrace, requests: dict[str, tuple[str, ...]]
    ) -> ReadSnapshot:
        position = self.position + 1
        return ReadSnapshot(
            basis=Basis(str(trace.run_id), position, position, self.job_id, 1),
            required=tuple(self.labels),
            verified=tuple(self.verified),
            unavailable=tuple(self.unavailable),
            excluded=tuple(self.excluded),
            requested=tuple(ref for refs in requests.values() for ref in refs),
            model_available=max(state["model_calls"], trace.model_calls) < self.max_model_calls
            and max(state["tool_calls"], trace.tool_calls) < self.max_tool_calls,
            blocked=bool(self.model_stop)
            or bool(
                state["messages"] and isinstance(state["messages"][-1], AIMessage) and not requests
            ),
        )

    # 동기 노드는 LangGraph가 별도 스레드에서 실행한다. 원 관찰과 등록부는 원 루프에서만 읽는다.
    async def _prepare(self, state: _State, runtime: Runtime[RunTrace]) -> dict:
        runtime.context.raise_if_stopped()
        self._collect(state)
        self.proposed = self._requests(state)
        return {"snapshot": self._snapshot(state, runtime.context, self.proposed)}

    async def _commit(self, state: _State, runtime: Runtime[RunTrace]) -> dict:
        trace = runtime.context
        trace.raise_if_stopped()
        requests = self._requests(state)
        current = self._snapshot(state, trace, requests)
        proposal = state["proposal"]
        if requests != self.proposed or current != state["snapshot"] or proposal != decide(current):
            raise ValueError("조회 판단의 실행 위치나 근거가 바뀌었습니다.")
        self.position = current.basis.step_no
        if proposal.kind == "model":
            return {}
        if proposal.kind == "read" and not self._still_allowed(trace.task):
            # 원문과 후보 선택이 더는 일치하지 않으면 묶음 전체를 폐기한다.
            self.stop_cause = ReadCause.SCOPE_CHANGED
            self.model_stop = "조회 범위가 바뀌어 실행하지 않았습니다."
            current = replace(current, blocked=True)
            proposal = decide(current)
        if proposal.kind == "read":
            self.seen_ids.update(requests)
            skipped = []
            for call_id, refs in requests.items():
                pending = tuple(ref for ref in refs if ref in proposal.evidence_refs)
                if pending:
                    self.batch[call_id] = pending
                else:
                    skipped.append(
                        ToolMessage(
                            "이미 확인을 마친 조회입니다.",
                            tool_call_id=call_id,
                            name=self.goals[refs[0]].tool,
                        )
                    )
            return {"messages": skipped} if skipped else {}

        self.finished = current
        self._refresh_results()
        # 종료 알림에는 원 자료를 싣지 않는다. 사용자용 답변은 알림이 끝난 뒤 조립한다.
        if self.verified:
            return {"proposal": proposal, "direct_answer": "조회 처리를 마쳤습니다."}
        return {"proposal": proposal, "failure": "필수 조회 결과를 확인하지 못했습니다."}

    def _review(self, budget_available: bool) -> ReplanReview:
        if self.finished is None:
            return ReplanReview("stop", None, blocker=ReadCause.INVALID_PLAN)
        # 원 결과가 불명인데 근거까지 철회되면 확인도 대안 요청도 시작할 수 없다.
        if any(self.causes.get(ref) != ReadCause.RESULT_UNKNOWN for ref in self.unconfirmed):
            return ReplanReview(
                "stop", self.finished.basis, blocker=self.stop_cause or ReadCause.STALE
            )
        return review_reads(
            self.finished.basis,
            {ref: self.causes.get(ref, ReadCause.INVALID_PLAN) for ref in self.labels},
            self.alternatives,
            budget_available=self.finished.model_available and budget_available,
            stopped=self.stop_cause,
        )

    def report(self, result: TaskResult, *, budget_available: bool = False) -> ReadReport:
        if self.finished is None:
            return ReadReport(
                result, (), review=ReplanReview("stop", None, blocker=ReadCause.INVALID_PLAN)
            )
        self._refresh_results()
        current = self.finished
        parts = []
        missing = self.model_stop or "추가 조회를 진행할 수 없습니다."
        fallback = self.stop_cause or ReadCause.INVALID_PLAN
        if not current.blocked and not current.model_available and not current.requested:
            missing = "조회 한도에 도달해 실행하지 못했습니다."
            fallback = ReadCause.LIMIT
        items = tuple(
            GoalResult(
                ref,
                label,
                self.facts.get(ref, "missing"),
                self.verified.get(ref)
                or self.excluded.get(ref)
                or self.unavailable.get(ref, missing),
                self.causes.get(ref, fallback),
            )
            for ref, label in self.labels.items()
        )
        for item in items:
            # 자유 요청의 내부 필드 이름을 실패·생략 안내에 포함하지 않는다.
            name = self.public_labels.get(item.ref, item.label)
            parts.append(item.message if item.status == "met" else f"{name} · {item.message}")
        review = self._review(budget_available)
        reason = _STOP_MESSAGES.get(review.blocker)
        if review.blocker == ReadCause.NO_PROGRESS and any(
            item.cause == ReadCause.NO_PROGRESS for item in items
        ):
            # 항목에 도구가 확인한 구체적인 중단 사유가 있다.
            reason = None
        if reason and all(item.message != reason for item in items):
            parts.append(reason)
        elif (
            self.model_stop
            and not reason
            and all(item.message != self.model_stop for item in items)
        ):
            parts.append(self.model_stop)
        elif current.requested and not current.blocked:
            parts.append("이미 처리한 조회가 반복돼 탐색을 멈췄습니다.")
        status = TaskStatus.FAILED
        if self.verified and len(self.verified) + len(self.excluded) == len(items):
            status = TaskStatus.COMPLETED
        elif self.verified:
            status = TaskStatus.PARTIAL_FAILED
        return ReadReport(
            result.model_copy(update={"message": "\n".join(parts), "status": status}),
            items,
            review=review,
        )

    def _still_allowed(self, task: Task) -> bool:
        return all(goal.task == task for goal in self.goals.values())

    def _withdrawn_proofs(self) -> set[str]:
        stale = set()
        for ref, checks in self.proof_checks.items():
            try:
                if not any(check() is True for check in checks):
                    stale.add(ref)
            except Exception:
                stale.add(ref)
        return stale

    def _refresh_results(self) -> None:
        for ref in self._withdrawn_proofs():
            self._block(
                ref, ReadCause.STALE, "조회 근거의 유효성을 확인하지 못했습니다.", "unknown"
            )


class _RequestAgent(_ReadAgent):
    """실행 전 계획 교정과 조회 후 대안 생성을 분리한다."""

    def __init__(
        self, model, tools, options, coverage, routes, max_model_calls, max_tool_calls, limits
    ):
        self.limits = limits
        self.budget: ReadBudget
        self.again = False
        self.stalled: set[str] = set()
        self.options = options
        self.coverage = coverage
        self.selected = {f"item-{i}": option for i, option in enumerate(options, 1)}
        self.order: dict[str, ReadStep] = {}
        self.started: set[tuple[str, str]] = set()
        self.issued: set[str] = set()
        self.versions: dict[str, int | None] = {}
        self.plan_ids: set[str] = set()
        self.hybrid = HybridPlanning() if routes and routes.llm_gateway == "hybrid" else None
        self.alternative_request: AlternativeRequest | None = None
        self.alternative: AlternativeProposal | None = None
        self.revision: ReadRevision | None = None
        self.applied: dict[str, ReadRoute] = {}
        self.route_tools = {
            route.tool
            for option in options
            for route in option.alternative_methods
            if isinstance(route, ReadRoute)
        }
        goals = tuple(option.goal for option in options)
        super().__init__(
            model,
            tools,
            goals,
            routes,
            max_model_calls,
            max_tool_calls,
            extra_tools=self.route_tools,
        )
        # 모델 대기 중 변경된 원본도 새 기준으로 받아들이지 않는다.
        self.original_versions = tuple(self._revision(option) for option in options)
        self.bindings = gateway.ToolBindings([plan_tool(options)])
        self.original_task = goals[0].task.model_copy(deep=True)
        self.repair_scope: dict | None = None
        self.choice: ReadChoice | None = None
        self.confirmed = False
        self.labels = {"request": "조회 목표"}
        self.plan: ReadPlan | None = None
        self.plan_version = 0
        self.selection: tuple[Selection, ...] = ()

    def _identity(self, ref: str) -> tuple:
        return super()._identity(ref), self.selected[ref].inputs

    def _register_tools(self, graph):
        # 각 분기는 같은 RunTrace와 기존 Dispatcher를 쓴다. 미준비 호출은 넣지 않는다.
        single = StateGraph(AgentState, context_schema=RunTrace)
        self.dispatcher.register(single, END)
        single.add_edge(START, "tools")
        self.single_read = single.compile()
        graph.add_node("tools", self._run_steps, input_schema=AgentState)
        graph.add_edge("tools", "prepare")

    def _register_finish(self, graph):
        if not any(o.alternative_methods for o in self.options):
            return END
        # 실제로 다른 경로를 검증·적용한 경우에만 다음 판단 위치를 연다.
        add_leaf(graph, "alternative", self._propose_alternative)
        if self.route_tools:
            add_leaf(graph, "revise", self._apply_revision)
            graph.add_edge("alternative", "revise")
            graph.add_conditional_edges(
                "revise", lambda _: "alternative" if self.again else END, ["alternative", END]
            )
        else:
            graph.add_edge("alternative", END)
        return "alternative"

    def _turn_bindings(self, state, trace):
        if self.alternative_request is not None:
            return gateway.ToolBindings([self.alternative_request.schema()])
        return super()._turn_bindings(state, trace)

    def _requests(self, state):
        # 상위 그래프가 승인하는 것은 조회 계획이다. 실제 실행은 준비된 분기에 한한다.
        if self.model_stop:
            return {}
        return {key: step.refs for key, step in self.order.items() if key not in self.seen_ids}

    def _tool_call_error(self, calls, model_calls, tool_calls):
        expected = AlternativePlan if self.alternative_request is not None else ReadPlan
        if (
            len(calls) != 1
            or calls[0]["name"] != expected.__name__
            or not (calls[0].get("id") or "").strip()
        ):
            return "조회 목표를 한 번에 구분하지 못했습니다."
        identifier = calls[0]["id"]
        if self.alternative_request is not None:
            if identifier in self.plan_ids or identifier in self.seen_ids:
                return "이미 사용한 호출입니다."
        self.plan_ids.add(identifier)
        return None

    def _still_allowed(self, task: Task) -> bool:
        if not self.plan or not super()._still_allowed(task):
            return False
        try:
            return (
                select(task, self.options, self.plan, self.coverage, confirmed=self.confirmed)
                == self.selection
            )
        except Exception:
            return False

    def _bind_goals(self) -> None:
        self.labels = {}
        self.goals = {}
        self.selected = {}
        for i, choice in enumerate(self.selection, 1):
            ref = f"item-{i}"
            if choice.number is None:
                self.labels[ref] = f"요청 {i}"
                self._block(ref, ReadCause.UNSUPPORTED, "지원하지 않는 요청이 포함되어 있습니다.")
                continue
            option = self.options[choice.number - 1]
            goal = option.goal
            self.labels[ref] = goal.label
            self.public_labels[ref] = option.description
            if choice.missing:
                self._block(ref, ReadCause.OMITTED, "조회 계획에서 빠져 실행하지 않았습니다.")
            else:
                self.goals[ref] = goal
                self.selected[ref] = option
                self.alternatives[ref] = option.replan_on
                self.versions[ref] = self.original_versions[choice.number - 1]
        self.targets = self._group(self.goals)
        groups = {str(uuid4()): refs for refs in self.targets.values()}
        steps = compile_steps(groups, self.selected, self.specs)
        self.order = {step.call_id: step for step in steps}

    @staticmethod
    def _revision(option: ReadOption) -> int | None:
        try:
            value = option.revision() if option.revision is not None else 0
        except Exception:
            return None
        return value if type(value) is int and value >= 0 else None

    def _refresh_results(self) -> None:
        # 원본이나 제한이 한 번 바뀌면 값이 같아져도 후속과 답변에 재사용하지 않는다.
        if not self.order:
            return
        stale = {
            ref
            for ref, option in self.selected.items()
            if self.versions[ref] is None or self._revision(option) != self.versions[ref]
        }
        stale.update(
            ref for ref, route in self.applied.items() if not route.permits(self.original_task)
        )
        # 대안이 없어도 다른 도구를 기다리는 동안 이전 관찰이 철회될 수 있다.
        stale.update(self._withdrawn_proofs())
        # 실패한 후속에도 이전 근거에 묶인 사유와 대안 검토 자격이 남아 있을 수 있다.
        invalidated = set()
        while stale:
            invalidated.update(stale)
            for ref in stale:
                self._block(
                    ref,
                    ReadCause.STALE,
                    "조회 근거의 유효성을 확인하지 못했습니다.",
                    "unknown" if ref in self.issued else "missing",
                )
            stale = {
                ref
                for step in self.order.values()
                if stale.intersection(step.requires)
                for ref in step.refs
                if ref not in invalidated
            }

    def allowed(self, call_id: str, task: Task, *, admitted: int | None = None) -> bool:
        if not self._permitted(call_id, task):
            return False
        step = self.order[call_id]
        if self._limited(step, admitted=admitted):
            return False
        self.issued.update(step.refs)
        return True

    def _limited(self, step: ReadStep, *, admitted: int | None = None) -> bool:
        trace = self.budget.trace
        cause = self.budget.blocker(trace, admitted=admitted)
        if (
            not cause
            and trace.tool_calls >= self.max_tool_calls
            and not self.issued.intersection(step.refs)
        ):
            cause = ReadCause.LIMIT
        if not cause:
            return False
        for ref in step.refs:
            if ref not in self.issued and ref not in self.unavailable:
                self._block(ref, cause, _STOP_MESSAGES.get(cause, "조회 범위가 바뀌었습니다."))
        return True

    def _review(self, budget_available: bool) -> ReplanReview:
        review = super()._review(budget_available)
        if review.action == "stop" and review.blocker is None:
            for cause in (ReadCause.DEADLINE, ReadCause.COST_UNKNOWN, ReadCause.LIMIT):
                if cause in self.causes.values():
                    return replace(review, blocker=cause)
            if any(
                self.causes.get(ref) in (ReadCause.NO_MATCH, ReadCause.INSUFFICIENT_EVIDENCE)
                for ref in self.stalled
            ):
                return replace(review, blocker=ReadCause.NO_PROGRESS)
        return review

    def _permitted(self, call_id: str, task: Task) -> bool:
        step = self.order[call_id]
        self._refresh_results()
        return (
            super().allowed(call_id, task)
            and step.readiness(self.verified, self.values, self.unavailable, self.excluded)
            == "ready"
            and not any(ref in self.unavailable or ref in self.excluded for ref in step.refs)
        )

    def _resolve(self, step: ReadStep) -> Literal["wait", "ready", "closed"]:
        if self.budget.trace.stop_requested.is_set():
            return "closed"
        # 실제 호출을 만들기 전에 닫는다. 생략은 도구 결과나 새 판단의 근거가 아니다.
        state = step.readiness(self.verified, self.values, self.unavailable, self.excluded)
        if state in ("wait", "ready"):
            return state
        for ref in step.refs:
            if ref in self.unavailable:
                continue
            if state == "excluded":
                self.facts[ref] = "excluded"
                self.causes[ref] = ReadCause.EXCLUDED
                self.excluded[ref] = "요청 조건에 해당하지 않아 생략했습니다."
            elif state == "unknown":
                self._block(
                    ref,
                    ReadCause.CONDITION_UNKNOWN,
                    "조건을 판별할 수 없어 실행하지 않았습니다.",
                    "unknown",
                )
            else:
                self._block(
                    ref, ReadCause.PREREQUISITE, "선행 조회를 확인하지 못해 실행하지 않았습니다."
                )
        return "closed"

    def _bound_arguments(self, option: ReadOption) -> tuple[Arguments, tuple[str, str]]:
        goal = option.goal
        args = deepcopy(goal.arguments)
        sources = {o.key: key for key, o in self.selected.items() if o.key}
        for link in option.inputs:
            value = self.values.get(sources.get(link.source, ""))
            if value not in link.allowed:
                raise ValueError("선행 코드가 유효하지 않습니다.")
            args[link.argument] = value
        checked = validate_arguments(self.specs[goal.tool].tool, args)
        if any(getattr(checked, link.argument) != args[link.argument] for link in option.inputs):
            raise ValueError("선행 코드가 바뀌었습니다.")
        # 같은 조회를 기본값이나 자료형만 바꿔 재발행하지 않는다. 실제 호출은 원 인자를 쓴다.
        return args, _key(goal.tool, checked.model_dump(mode="json"))

    def _call(self, step: ReadStep) -> ToolCall | ReadCause:
        option = self.selected[step.refs[0]]
        args, key = self._bound_arguments(option)
        if key in self.started:
            return ReadCause.DUPLICATE
        self.started.add(key)
        return ToolCall(name=option.goal.tool, args=args, id=step.call_id, type="tool_call")

    async def _run_steps(self, state: AgentState, runtime: Runtime[RunTrace]) -> dict:
        trace = runtime.context

        async def execute(step: ReadStep):
            if trace.stop_requested.is_set():
                return
            call_id = step.call_id
            if self.revision and (self.unconfirmed or not self._revision_current(trace)):
                for ref in step.refs:
                    if ref not in self.unavailable:
                        self._block(ref, ReadCause.PREREQUISITE, "추가 조회를 중단했습니다.")
                return
            if self._limited(step):
                return
            try:
                call = (
                    self._call(step)
                    if self._permitted(call_id, trace.task)
                    else ReadCause.SCOPE_CHANGED
                )
            except (ValueError, TypeError):
                call = ReadCause.INVALID_INPUT
            if isinstance(call, ReadCause):
                for ref in step.refs:
                    if ref not in self.unavailable:
                        self._block(ref, call, "선행 결과나 조회 범위를 확인하지 못했습니다.")
                return
            try:
                result = await self.single_read.ainvoke(
                    {
                        "messages": [AIMessage(content="", tool_calls=[call])],
                        "model_calls": state["model_calls"],
                        "tool_calls": 1,
                    },
                    config={"recursion_limit": self.dispatcher.extra_steps + 3},
                    context=trace,
                )
            except asyncio.CancelledError:
                # 한 도구가 시작 직전 중단돼도 다른 분기를 취소하지 않는다.
                # 모든 분기 정리 후 schedule 바깥에서 원 실행의 중단을 전파한다.
                if not trace.stop_requested.is_set():
                    raise
                return
            # 이미 시작한 다른 분기는 정리하되 늦은 관찰을 이전 계획에도 반영하지 않는다.
            if trace.stop_requested.is_set():
                return
            reply = result["messages"][-1]
            if not isinstance(reply, ToolMessage) or reply.tool_call_id != call_id:
                reply = None
            self._refresh_results()
            permitted = (
                self._revision_current(trace) if self.revision else self._still_allowed(trace.task)
            )
            outcome = self.outcomes.pop(call_id, None)
            for ref in step.refs:
                # 근거가 바뀌면 본문 검증은 건너뛰어도 이미 발행된 호출의 불확실성은 남는다.
                if ref in self.issued and _unconfirmed(self.goals[ref].tool, reply, outcome):
                    self.unconfirmed.add(ref)
                # 이미 실행한 조회는 필드마다 출처가 다를 수 있다. 유효한 나머지는 보존한다.
                if not permitted or ref not in self.issued:
                    if ref not in self.unavailable:
                        self._block(
                            ref,
                            ReadCause.SCOPE_CHANGED,
                            "조회 범위가 바뀌어 결과를 제외했습니다.",
                            "unknown" if ref in self.issued else "missing",
                        )
                elif ref not in self.unavailable:
                    self._record(ref, reply, outcome)
                self.observations.pop(ref, None)

        steps = tuple(self.order[key] for key in self.batch)
        await schedule(steps, self._resolve, execute)
        trace.raise_if_stopped()
        self.batch.clear()
        self._refresh_results()
        return {"tool_calls": trace.tool_calls}

    def _current(self, task: Task) -> bool:
        # 최초 계획과 추가 질문은 전체 후보를 대상으로 한다.
        for opt, original in zip(self.options, self.original_versions, strict=True):
            if original is None or original != self._revision(opt):
                return False
        return self._same_request(task)

    def accepts_edit(self) -> bool:
        if not self.plan or self.choice:
            return self._current(self.original_task)
        # 실행 중에는 선택하지 않은 후보의 자료 버전과 원 요청이 무관하다.
        return (
            self._still_allowed(self.original_task)
            and all(
                self.versions[ref] is not None and self._revision(opt) == self.versions[ref]
                for ref, opt in self.selected.items()
            )
            and all(route.permits(self.original_task) for route in self.applied.values())
        )

    def _same_request(self, task: Task) -> bool:
        if task != self.original_task:
            return False
        if self.repair_scope is not None:
            try:
                return matches(task, self.options, task.goal) == self.repair_scope
            except Exception:
                return False
        return True

    def _before_model_send(self, trace: RunTrace):
        admitted = None

        def guard():
            nonlocal admitted
            trace.raise_if_stopped()
            # invoke_model은 이미 이번 논리 호출을 셌다. 실제 시도별 예약은 Gateway만 한다.
            cause = self.budget.blocker(trace, admitted=admitted)
            if (
                cause
                or trace.model_calls > self.max_model_calls
                or trace.tool_calls >= self.max_tool_calls
            ):
                self.stop_cause = cause or ReadCause.LIMIT
                raise ValueError("새 판단을 전송할 수 없습니다.")
            if admitted is None:
                summary = trace.usage.summary()
                admitted = summary.total_requests if summary else 0
            if self.alternative_request is not None:
                if not self._alternative_current(trace):
                    raise ValueError("대안 검토 범위가 바뀌었습니다.")
                return
            if not self._current(trace.task):
                raise ValueError("검토하던 요청의 근거가 바뀌었습니다.")

        return on_owner_loop(guard)

    def _reconsider(self, state: AgentState, trace: RunTrace, *, ambiguous: bool):
        self.stop_cause = ReadCause.INVALID_PLAN
        self.model_stop = "조회 목표와 범위를 확인하지 못했습니다."
        task = trace.task
        if not self._current(task):
            self.stop_cause = ReadCause.STALE
            return
        scope = matches(task, self.options, task.goal)
        if not any(verdict != "denied" for verdict in scope.values()):
            return
        if self.repair_scope is None:
            self.repair_scope = scope
            if (
                not ambiguous
                and "ask" not in scope.values()
                and self.budget.blocker(trace) is None
                and self._followup_budget(state, trace, tools=0)
            ):
                # 새 판단은 원래 그래프의 prepare → decide → commit을 다시 거친다.
                self.model_stop = None
                self.stop_cause = None
                return
        self.choice = choices_for(task, self.options, self.coverage)

    def accept(self, trace: RunTrace, plan: ReadPlan, *, confirmed: bool = False):
        selection = select(trace.task, self.options, plan, self.coverage, confirmed=confirmed)
        self.confirmed = confirmed
        self.plan, self.selection = plan, selection
        self._bind_goals()
        self.plan_version = 1
        if trace.tool_calls + len(self.order) > self.max_tool_calls:
            self.stop_cause = ReadCause.LIMIT
            self.model_stop = "호출 한도에 도달해 추가 도구를 실행하지 않았습니다."

    def _receive_plan(self, trace: RunTrace, reply: AIMessage):
        if not reply.tool_calls:
            raise InvalidProposal
        try:
            plan = ReadPlan.model_validate(reply.tool_calls[0]["args"])
        except ValidationError as exc:
            raise InvalidProposal from exc
        self.accept(trace, plan)

    async def _reason(self, state: AgentState, runtime: Runtime[RunTrace]) -> dict:
        trace = runtime.context
        if cause := self.budget.blocker(trace):
            self.stop_cause = cause
            self.model_stop = _STOP_MESSAGES.get(cause, "조회 범위가 바뀌었습니다.")
            return {"model_calls": trace.model_calls}
        if self.hybrid:
            return await self._hybrid_plan(state, trace)
        repair = self.repair_scope is not None
        if repair:
            if not self._current(trace.task):
                self.stop_cause = ReadCause.SCOPE_CHANGED
                self.model_stop = "조회 범위가 바뀌어 재판단하지 않았습니다."
                return {"model_calls": trace.model_calls}
            if not self._followup_budget(state, trace, tools=0):
                self.stop_cause = ReadCause.LIMIT
                self.model_stop = "호출 한도에 도달해 재판단하지 않았습니다."
                return {"model_calls": trace.model_calls}
        messages = plan_messages(trace.task, self.options, repair=repair)
        update = await super()._reason({**state, "messages": messages}, runtime)
        trace.raise_if_stopped()
        result = {"model_calls": trace.model_calls}
        if "terra_from" in update:
            result["terra_from"] = update["terra_from"]
        if self.model_stop:
            return result
        # 비용·대기 한도에 닿아도 이미 받은 답으로 내부 선택지를 만들 수 있다.
        # 새 모델 판단과 실제 조회는 각 시작 지점에서 한도를 다시 확인한다.
        cause = self.budget.blocker(trace)
        if cause in (ReadCause.DEADLINE, ReadCause.SCOPE_CHANGED):
            self.stop_cause = cause
            self.model_stop = _STOP_MESSAGES.get(cause, "조회 범위가 바뀌었습니다.")
            return result
        # 원문·이전 모델 본문·업체 오류를 교정 지침에 복사하지 않는다.
        reply = update["messages"][-1]
        try:
            try:
                self._receive_plan(trace, reply)
            except (InvalidProposal, NeedsChoice) as exc:
                self._reconsider(state, trace, ambiguous=isinstance(exc, NeedsChoice))
        except Exception:
            self.stop_cause = ReadCause.INVALID_PLAN
            self.model_stop = "조회 목표와 범위를 확인하지 못했습니다."
        return result

    async def _hybrid_plan(
        self, state: AgentState, trace: RunTrace, request: AlternativeRequest | None = None
    ) -> dict:
        try:
            result = await self.hybrid.decide(self, trace, state, request)
            if isinstance(result, Initial):
                if result.ambiguous:
                    self._reconsider(state, trace, ambiguous=True)
                else:
                    self.accept(trace, result.plan)
                    self.hybrid.remember(self, result)
            else:
                self.alternative = result
        except Exception as exc:
            # 혼합 계획은 본문을 잘라 쓰거나 교정·다른 모델로 다시 요청하지 않는다.
            trace.raise_if_stopped()
            self.stop_cause = (
                self.stop_cause
                or self.budget.blocker(trace)
                or (
                    ReadCause.INVALID_PLAN
                    if isinstance(exc, ValueError)
                    else ReadCause.MODEL_STOPPED
                )
            )
            self.model_stop = model_failure(exc, "조회 계획을 확인하지 못했습니다.")
        return {"model_calls": trace.model_calls}

    def _can_plan(self, trace: RunTrace) -> bool:
        counts = AgentState(messages=[], model_calls=trace.model_calls, tool_calls=trace.tool_calls)
        return (
            self.budget.replans < self.limits.max_replans
            and self.budget.blocker(trace) is None
            and trace.tool_calls < self.max_tool_calls
            and self._followup_budget(counts, trace, tools=0)
        )

    def _untried(self, ref: str) -> ReadOption:
        """이름이나 기본값만 다른 조회를 모델 판단 전부터 제외한다."""
        option = self.selected[ref]
        methods = []
        for route in option.alternative_methods:
            if isinstance(route, str):
                methods.append(route)
            else:
                goal = replace(option.goal, tool=route.tool, arguments=route.arguments)
                try:
                    _, key = self._bound_arguments(replace(option, goal=goal))
                except (TypeError, ValueError):
                    continue
                if key not in self.started:
                    methods.append(route)
        return replace(option, alternative_methods=tuple(methods))

    def _alternative_current(self, trace: RunTrace) -> bool:
        request = self.alternative_request
        # 선택 범위는 원문 전체로 대조한다. 버전 무효화는 선택한 항목과 그 후손에 전파한다.
        self._refresh_results()
        if (
            request is None
            or self.finished is None
            or self.finished.basis != request.basis
            or str(trace.run_id) != request.basis.run_id
            or trace.suspended
            or not self._same_request(trace.task)
            or not self._still_allowed(trace.task)
            or any(self.causes.get(t.ref) != t.cause for t in request.targets)
            or any(
                self._untried(t.ref).methods_for(trace.task) != t.methods for t in request.targets
            )
        ):
            self.stop_cause = self.stop_cause or ReadCause.STALE
            return False
        return True

    async def _propose_alternative(self, state: AgentState, runtime: Runtime[RunTrace]) -> dict:
        trace = runtime.context
        trace.raise_if_stopped()
        self.again = False
        if self.choice or self.alternative_request is not None:
            return {}
        self._refresh_results()
        review = self._review(True)
        if review.action != "replan" or review.basis is None:
            return {}
        targets = []
        for ref in review.targets:
            option = self.selected[ref]
            if self.budget.stalled_out(ref):
                self.alternatives.pop(ref, None)
                self.stalled.add(ref)
                continue
            methods = self._untried(ref).methods_for(trace.task)
            if methods:
                targets.append(
                    AlternativeTarget(ref, self.public_labels[ref], self.causes[ref], methods)
                )
            elif option.alternative_methods or self.revision:
                if self.causes[ref] != ReadCause.READ_FAILED and option.methods_for(trace.task):
                    self.stalled.add(ref)
                self.alternatives.pop(ref, None)
        if not targets:
            return {}
        if not self._can_plan(trace):
            self.stop_cause = self.budget.blocker(trace) or ReadCause.LIMIT
            return {}
        basis = review.basis
        if self.revision:
            # 새 판단 위치만 전진한다. 실행권과 세대는 바꾸지 않는다.
            basis = replace(basis, step_no=basis.step_no + 1, run_version=basis.run_version + 1)
            self.finished = replace(self.finished, basis=basis)
        request = self.alternative_request = AlternativeRequest(basis, tuple(targets))
        if not self._alternative_current(trace):
            return {}
        if self.hybrid and (self.conflicts or self.hybrid.consumed):
            if not self.hybrid.eligible(self, request):
                self.stop_cause = ReadCause.NO_ALTERNATIVE
                return {}
            self.budget.replans += 1
            return await self._hybrid_plan(state, trace, request)
        self.budget.replans += 1
        # 원 그래프의 역할 선택, 송신 가드, 종료 사유 검사와 집계를 유지한다.
        # 이전 모델 응답과 도구 본문은 포함하지 않는다. 반환된 호출은 실행 큐에 넣지 않는다.
        update = await AgentRuntime._reason(
            self, {**state, "messages": request.messages()}, runtime
        )
        trace.raise_if_stopped()
        counts = {"model_calls": trace.model_calls}
        if not self._alternative_current(trace):
            return counts
        if update.get("failure"):
            self.stop_cause = self.stop_cause or ReadCause.MODEL_STOPPED
            return counts
        if cause := self.budget.blocker(trace):
            self.stop_cause = cause
            return counts
        replies = update.get("messages")
        if not replies or not replies[-1].tool_calls:
            self.stop_cause = ReadCause.INVALID_PLAN
            return counts
        try:
            self.alternative = request.resolve(replies[-1].tool_calls[0]["args"])
        except ValueError:
            self.stop_cause = ReadCause.INVALID_PLAN
        else:
            if self.alternative is None:
                self.stop_cause = ReadCause.NO_ALTERNATIVE
        return counts

    def _revision_current(self, trace: RunTrace) -> bool:
        if self.revision is None or self.finished is None:
            return False
        basis = self.revision.basis
        if self.alternative_request and self.alternative_request.basis != basis:
            basis = replace(basis, step_no=basis.step_no + 1, run_version=basis.run_version + 1)
        return (
            basis == self.finished.basis
            and basis.run_id == str(trace.run_id)
            and not trace.suspended
            and self._same_request(trace.task)
            and self._still_allowed(trace.task)
        )

    def _prepare_revision(
        self, routes: dict[str, ReadRoute]
    ) -> tuple[dict[str, ReadOption], tuple[ReadStep, ...]]:
        resumed = pending_descendants(
            tuple(self.order.values()), set(routes), set(self.verified), self.issued, self.causes
        )
        options = dict(self.selected)
        groups = {}
        for ref, option in self.selected.items():
            if ref in routes:
                route = routes[ref]
                goal = replace(option.goal, tool=route.tool, arguments=route.arguments)
                option = options[ref] = replace(option, goal=goal)
                _, key = self._bound_arguments(option)
                if key in self.started:
                    raise ValueError("이미 발행한 조회입니다.")
                group = ("replace", key)
            elif ref in resumed:
                group = ("resume", self._identity(ref))
            else:
                continue
            groups.setdefault(group, []).append(ref)
        ids = {str(uuid4()): tuple(refs) for refs in groups.values()}
        steps = compile_steps(ids, options, self.specs)
        for step in steps:
            if len({options[ref].goal.field for ref in step.refs}) != len(step.refs):
                raise ValueError("한 조회에서 같은 필드를 여러 목표로 사용할 수 없습니다.")
            if (
                step.refs[0] in routes
                and step.readiness(self.verified, self.values, self.unavailable, self.excluded)
                != "ready"
            ):
                raise ValueError("대안의 선행 조건을 확인하지 못했습니다.")
        # 대안은 하나씩 실행한다. 앞선 결과가 불명이면 다음 조회를 시작하지 않는다.
        return options, tuple(replace(step, resource=None) for step in steps)

    async def _apply_revision(self, state: AgentState, runtime: Runtime[RunTrace]) -> dict:
        trace = runtime.context
        trace.raise_if_stopped()
        proposal, request = self.alternative, self.alternative_request
        if proposal is None or request is None:
            return {}
        if cause := self.budget.blocker(trace):
            self.alternative = None
            self.stop_cause = cause
            return {}
        if not self._alternative_current(trace):
            self.alternative = None
            return {}
        try:
            available = {t.ref: self._untried(t.ref) for t in request.targets}
            routes = resolve_routes(
                trace.task, request, proposal, self._review(True), available, self.causes
            )
            if not routes:
                return {}
            options, steps = self._prepare_revision(routes)
        except (ValueError, TypeError):
            self.alternative = None
            self.stop_cause = ReadCause.INVALID_PLAN
            return {}
        self.alternative = None
        if trace.tool_calls + len(steps) > self.max_tool_calls:
            self.stop_cause = ReadCause.LIMIT
            return {}
        trace.raise_if_stopped()
        if not self._alternative_current(trace):
            return {}

        # 한 판단을 한 번만 소비하고, 이전에 확인한 다른 항목의 근거는 계속 검사한다.
        changed = {ref for step in steps for ref in step.refs}
        previous = self.revision
        # 같은 판단 위치에서 계획을 확정한다. 다음 판단을 열 때에만 step_no가 증가한다.
        basis = replace(proposal.basis, run_version=proposal.basis.run_version + 1)
        self.finished = replace(self.finished, basis=basis)
        self.alternative_request = None
        self.plan_version += 1
        self.applied.update(routes)
        self.revision = ReadRevision(
            basis,
            tuple(ref for ref in options if ref in self.applied),
            tuple(
                ref
                for ref in options
                if (ref in changed and ref not in routes) or (previous and ref in previous.resumed)
            ),
            previous.reused if previous else tuple(ref for ref in options if ref in self.verified),
        )
        for target in request.targets:
            if target.ref not in routes:
                # 명시적으로 보류한 항목에 대해 같은 판단을 다시 열지 않는다.
                self.alternatives.pop(target.ref, None)
        self.selected = options
        for ref in changed:
            self.conflicts.discard(ref)
            self.goals[ref] = options[ref].goal
            self.unavailable.pop(ref, None)
            self.causes.pop(ref, None)
            self.facts.pop(ref, None)
            self.issued.discard(ref)
        for step in steps:
            self.order[step.call_id] = step
            self.batch[step.call_id] = step.refs
        counts = await self._run_steps(state, runtime)
        self._refresh_scope(trace)
        for ref in routes:
            if ref in self.issued:
                self.budget.record_search(ref, self.causes[ref])
        self.again = True
        if self.verified:
            return {**counts, "failure": None, "direct_answer": "조회 처리를 마쳤습니다."}
        return {**counts, "failure": "필수 조회 결과를 확인하지 못했습니다."}

    def _refresh_scope(self, trace: RunTrace) -> None:
        if not self.plan or not self.order:
            return
        current = (
            self._revision_current(trace) if self.revision else self._still_allowed(trace.task)
        )
        if not current or self.budget.run_id != trace.run_id or trace.suspended:
            self.stop_cause = ReadCause.SCOPE_CHANGED
            for ref in self.selected:
                self._block(
                    ref,
                    ReadCause.SCOPE_CHANGED,
                    "조회 범위가 바뀌어 결과를 제외했습니다.",
                    "unknown" if ref in self.issued else "missing",
                )

    def expire(self, trace: RunTrace) -> TaskResult:
        """기한이 지난 미시작 조회와 이미 시작해 결과를 잃은 조회를 구별한다."""
        self.alternative = self.choice = None
        for ref in self.labels:
            if ref in self.causes:
                continue
            if ref in self.issued:
                self.unconfirmed.add(ref)
                self._block(
                    ref, ReadCause.RESULT_UNKNOWN, "조회 결과를 확인하지 못했습니다.", "unknown"
                )
            else:
                self._block(ref, ReadCause.DEADLINE, _STOP_MESSAGES[ReadCause.DEADLINE])
        complete = bool(self.verified) and len(self.verified) + len(self.excluded) == len(
            self.labels
        )
        self.stop_cause = None if self.unconfirmed or complete else ReadCause.DEADLINE
        if self.finished is None:
            self.finished = self._snapshot(
                AgentState(messages=[], model_calls=trace.model_calls, tool_calls=trace.tool_calls),
                trace,
                {},
            )
        return TaskResult(
            task_id=trace.task.task_id,
            status=TaskStatus.COMPLETED
            if complete
            else (TaskStatus.PARTIAL_FAILED if self.verified else TaskStatus.FAILED),
            message="조회 처리를 마쳤습니다." if complete else _STOP_MESSAGES[ReadCause.DEADLINE],
        )

    def finish(self, result: TaskResult, trace: RunTrace) -> None:
        # 최초 종료 결정 뒤 대안 응답을 기다리는 동안 마지막 성공이 철회될 수 있다.
        failure = result.message if result.status == TaskStatus.FAILED else None
        if self.budget.replans:
            self._refresh_scope(trace)
            self._refresh_results()
            if not self.verified:
                failure = "필수 조회 결과를 확인하지 못했습니다."
        trace.finish(failure=failure)

    def final_report(self, result: TaskResult, trace: RunTrace) -> ReadReport:
        # 종료 알림 중에도 취소·한도·범위가 달라질 수 있다. 근거 버전은 report에서 대조한다.
        trace.raise_if_stopped()
        self._refresh_scope(trace)
        proposal = self.alternative
        if proposal is not None and not self._alternative_current(trace):
            proposal = None
        if proposal is not None and (cause := self.budget.blocker(trace)):
            self.stop_cause = cause
            proposal = None
        # 마지막 허용 호출에서 받은 제안도 보관한다. 제안은 다음 호출의 허가가 아니다.
        report = self.report(result, budget_available=proposal is not None or self._can_plan(trace))
        report = replace(report, replans=self.budget.replans, plan_version=self.plan_version)
        if self.revision and self._revision_current(trace):
            reused = tuple(ref for ref in self.revision.reused if ref in self.verified)
            resumed = tuple(ref for ref in self.revision.resumed if ref in self.issued)
            report = replace(
                report, revision=replace(self.revision, reused=reused, resumed=resumed)
            )
        if (
            proposal is not None
            and report.review.action == "replan"
            and all(step.ref in report.review.targets for step in proposal.steps)
        ):
            return replace(report, alternative=proposal)
        return report


class PendingRead:
    """원 Runtime만 보관한다. 다른 서버와 화면에는 question만 전달한다."""

    def __init__(self, agent: _RequestAgent, trace: RunTrace, choice: ReadChoice, owned: bool):
        self._request: tuple[_RequestAgent, RunTrace] | None = (agent, trace)
        self._question = choice.question.model_copy(
            update={"expires_at": min(choice.question.expires_at, agent.budget.deadline)}
        )
        self._owned = owned
        self._run_id = trace.run_id
        self._timer: asyncio.TimerHandle | None = None
        if owned:
            delay = (self.question.expires_at - datetime.now(UTC)).total_seconds()
            self._timer = asyncio.get_running_loop().call_later(
                delay, PendingRead._expire, weakref.ref(self)
            )

    @property
    def run_id(self) -> UUID:
        return self._run_id

    @property
    def question(self) -> Clarification:
        return self._question

    @staticmethod
    def _expire(reference):
        if pending := reference():
            pending._close("expired")

    def _close(self, status: Literal["expired", "cancelled", "answered"]):
        if not self._request:
            return
        agent, trace = self._request
        self._request = None
        agent.choice = None
        if self._timer:
            self._timer.cancel()
        self._question = self.question.model_copy(update={"status": status})
        if status != "answered" and self._owned:
            trace.finish(cancelled=True)

    def cancel(self):
        self._close("cancelled")

    async def answer(self, task: Task, run_id: UUID, answer: ClarificationAnswer) -> ReadReport:
        if not self._request:
            raise ValueError("이미 닫힌 질문입니다.")
        agent, trace = self._request
        choice = agent.choice
        if datetime.now(UTC) >= self.question.expires_at or agent.budget.remaining() <= 0:
            self._close("expired")
            raise ValueError("만료된 질문입니다.")
        if (
            choice is None
            or run_id != self.run_id
            or trace.run_id != self.run_id
            or task != agent.original_task
            or trace.task != task
        ):
            raise ValueError("답변을 기다리는 원래 요청이 아닙니다.")
        if trace.stop_requested.is_set():
            self.cancel()
            raise asyncio.CancelledError
        label = self.question.resolve(answer)
        # 단일 이벤트 루프에서 첫 await 전에 한 번만 소비한다.
        self._close("answered")
        trace.log.event("clarification", "answered", call_id=self.question.question_id)
        index = next(i for i, opt in enumerate(self.question.preview.options) if opt.label == label)
        basis = agent.finished.basis if agent.finished else None
        agent.finished = None
        agent.model_stop = None
        agent.stop_cause = None
        if index == len(choice.plans):
            if self._owned:
                trace.finish(cancelled=True)
            return ReadReport(
                TaskResult(
                    task_id=task.task_id,
                    status=TaskStatus.CANCELLED,
                    message="조회하지 않았습니다.",
                ),
                (),
                review=ReplanReview("stop", basis, blocker=ReadCause.CANCELLED),
            )
        try:
            if not agent._current(task):
                raise ValueError("조회 근거가 바뀌었습니다.")
            agent.accept(trace, choice.plans[index], confirmed=True)
        except Exception:
            agent.stop_cause = ReadCause.SCOPE_CHANGED
            agent.model_stop = "조회 범위가 바뀌어 실행하지 않았습니다."
        return await _run_request(agent, trace, self._owned)


async def _run_request(agent: _RequestAgent, trace: RunTrace, owned: bool) -> ReadReport:
    try:
        trace.raise_if_stopped()
        window = asyncio.timeout(agent.budget.remaining())
        try:
            async with window:
                result = await agent.run(trace.task, trace=trace, finish_trace=False)
        except TimeoutError:
            if not window.expired():
                raise
            trace.raise_if_stopped()
            result = agent.expire(trace)
        trace.raise_if_stopped()
        if agent.choice and agent._current(trace.task):
            pending = PendingRead(agent, trace, agent.choice, owned)
            trace.log.event("clarification", "waiting", call_id=pending.question.question_id)
            return ReadReport(
                result.model_copy(
                    update={
                        "status": TaskStatus.WAITING_CLARIFICATION,
                        "message": pending.question.preview.title,
                    }
                ),
                (),
                pending,
                review=ReplanReview("wait", agent.finished.basis if agent.finished else None),
            )
    except asyncio.CancelledError:
        if owned:
            trace.finish(cancelled=True)
        raise
    except Exception:
        if owned:
            trace.finish(failure="조회 실행을 마치지 못했습니다.")
        raise
    if owned:
        agent.finish(result, trace)
    return agent.final_report(result, trace)


def _prepare_request(
    task: Task,
    model: BaseChatModel,
    *,
    tools: Sequence[ToolSpec],
    options: Sequence[ReadOption],
    coverage: Coverage,
    routes: ModelRoutes | None,
    max_model_calls: int,
    max_tool_calls: int,
    limits: ReadLimits,
) -> _RequestAgent:
    """교체를 확정하기 전에도 최초 접수와 같은 등록 검사를 거친다."""
    options = tuple(option.snapshot() for option in options)
    if any(option.goal.task != task for option in options):
        raise ValueError("조회 후보의 원 업무가 다릅니다.")
    descriptions = {option.description.strip() for option in options}
    if (
        not descriptions
        or "" in descriptions
        or len(descriptions) != len(options)
        or any(option.description != option.description.strip() for option in options)
    ):
        raise ValueError("조회 후보 설명을 서로 구별할 수 없습니다.")
    tools = tuple(tools)
    validate_options(options, {spec.tool.name: spec for spec in tools})
    return _RequestAgent(
        model, tools, options, coverage, routes, max_model_calls, max_tool_calls, limits
    )


async def run_read_request(
    task: Task,
    model: BaseChatModel,
    *,
    tools: Sequence[ToolSpec],
    options: Sequence[ReadOption],
    coverage: Coverage,
    on_event: EventHandler | None = None,
    trace: RunTrace | None = None,
    routes: ModelRoutes | None = None,
    max_model_calls: int = MAX_MODEL_CALLS,
    max_tool_calls: int = MAX_TOOL_CALLS,
    limits: ReadLimits = ReadLimits(),
) -> ReadReport:
    """자유 문장과 서버 등록 후보를 대조해 새 실행 안에서 목표별로 검증한다."""
    task = task.model_copy(deep=True)
    if trace is not None and (
        trace.task != task
        or on_event is not None
        or trace.model_calls
        or trace.tool_calls
        or trace.restoring_decision
        or trace.recovering
        or trace.suspended
    ):
        raise ValueError("같은 업무의 새 실행 추적만 전달하세요.")
    agent = _prepare_request(
        task,
        model,
        tools=tools,
        options=options,
        coverage=coverage,
        routes=routes,
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        limits=limits,
    )
    # 첫 await 이전에 원 실행 객체를 한 번만 선점한다. 스냅샷과 공용 이벤트에는 넣지 않는다.
    if trace is not None and vars(trace).setdefault("_read_owner", agent.job_id) != agent.job_id:
        raise ValueError("이미 시작한 조회 실행입니다.")
    current = trace or RunTrace(task, on_event)
    agent.budget = ReadBudget(limits, current)
    return await _run_request(agent, current, trace is None)


async def run_read_loop(
    task: Task,
    model: BaseChatModel,
    *,
    tools: Sequence[ToolSpec],
    goals: Sequence[ReadGoal],
    on_event: EventHandler | None = None,
    routes: ModelRoutes | None = None,
    max_model_calls: int = MAX_MODEL_CALLS,
    max_tool_calls: int = MAX_TOOL_CALLS,
) -> TaskResult:
    """개발 비교용 새 실행만 시작한다. 입력은 서버 등록부에서 만들고 앱에서 받지 않는다."""
    task = task.model_copy(deep=True)
    goals = tuple(replace(goal) for goal in goals)
    if any(g.task != task for g in goals):
        raise ValueError("조회 목표의 원 업무가 다릅니다.")
    agent = _ReadAgent(model, tuple(tools), goals, routes, max_model_calls, max_tool_calls)
    return (await _run(agent, task, on_event)).result


async def _run(agent: _ReadAgent, task: Task, on_event: EventHandler | None) -> ReadReport:
    result = await agent.run(task, on_event=on_event)
    return agent.report(result)
