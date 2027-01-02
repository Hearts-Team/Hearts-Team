"""기존 채팅 그래프의 조회 판단. 제안과 근거만 비교하고 실행권은 갖지 않는다."""

import json
from dataclasses import dataclass

from langchain_core.messages import AIMessage, ToolCall, ToolMessage

from app.contracts import ToolOutcome
from app.contracts.interfaces import ToolSpec

from . import planner
from .read_decision import Basis, ReadSnapshot, decide
from .read_limits import ReadLimits
from .read_review import ReadCause, review_reads
from .state import AgentState
from .trace import RunTrace


def _basis(trace: RunTrace, state: AgentState) -> Basis:
    # 같은 노드에서 동기적으로 판정하고 소비한다. 이 참조로 Worker에 작업을 등록하지 않는다.
    position = len(state["messages"])
    return Basis(str(trace.run_id), position, position, str(trace.task.task_id), 1)


def _previous(state: AgentState, call: ToolCall) -> str | None:
    """직전 단독 조회만 비교한다. 질문·수정·승인·다른 도구가 끼면 새 근거가 필요하다."""
    messages = state["messages"]
    if len(messages) < 2:
        return None
    request, reply = messages[-2:]
    if not (
        isinstance(request, AIMessage)
        and len(request.tool_calls) == 1
        and isinstance(reply, ToolMessage)
        and reply.status == "success"
        and reply.tool_call_id == request.tool_calls[0]["id"]
        and reply.name == request.tool_calls[0]["name"] == call["name"]
        and json.dumps(request.tool_calls[0]["args"], sort_keys=True)
        == json.dumps(call["args"], sort_keys=True)
    ):
        return None
    # 생략한 호출은 새 관찰로 세지 않는다. 같은 요청을 반복해도 최초 판단을 유지한다.
    return reply.response_metadata.get("read_outcome") or reply.response_metadata.get("7c_skip")


def intercept(
    state: AgentState, calls: list[ToolCall], specs: dict[str, ToolSpec], trace: RunTrace
) -> dict:
    """기존 등록·한도·선행 조건 검사를 통과한 요청만 받는다. 승인과 질문은 원 경로 전용."""
    if any(c["name"] not in specs or specs[c["name"]].needs_approval for c in calls):
        return {}
    previous = None
    index = None
    plan = state.get("plan", [])
    if len(calls) == 1:
        call = calls[0]
        name = call["name"]
        index = planner.select(plan, name)
        # 관찰은 도구 이름으로 첫 미완료 단계에 귀속된다. 앞 조회가 불확실할 때
        # 다른 목표의 성공을 그 근거로 쓰지 않도록 먼저 계획에서 도구를 구분한다.
        if (
            index is not None
            and plan[index]["outcome"] != "pending"
            and any(s["tool"] == name and planner.ready(plan, s) for s in plan[index + 1 :])
        ):
            trace.log.event("decision_7c", "stopped")
            return {
                "messages": [
                    ToolMessage(
                        "같은 도구의 미완료 단계를 구분할 수 없어 조회하지 않았습니다. "
                        "계획에서 조회 방법을 구분하거나 미확인 결과를 안내하세요.",
                        name=name,
                        tool_call_id=call["id"],
                    )
                ]
            }
        if not specs[name].stepper:
            previous = _previous(state, call)
    refs = tuple(str(i) for i in range(len(calls)))
    snapshot = ReadSnapshot(
        basis=_basis(trace, state),
        required=refs,
        verified=refs if previous == ToolOutcome.SUCCEEDED else (),
        unavailable=refs if previous == ToolOutcome.UNKNOWN else (),
        requested=refs,
        model_available=False,
    )
    proposal = decide(snapshot)
    if proposal.kind == "read":
        trace.log.event("decision_7c", "completed")
        return {}
    # 실제 도구를 호출하지 않으므로 observe_read로 보내거나 다른 단계의 성공으로 세지 않는다.
    trace.log.event("decision_7c", "stopped")
    return {
        "messages": [
            ToolMessage(
                "같은 조회를 반복하지 않았습니다. 직전 결과를 활용하거나 조회 조건을 확인하세요."
                if proposal.reason == "verified"
                else "직전 결과가 미확인입니다. 반복하지 말고 확인하지 못한 점을 안내하세요.",
                name=calls[0]["name"],
                tool_call_id=calls[0]["id"],
                response_metadata={"7c_skip": previous, "7c_step": index},
            )
        ]
    }


def unconfirmed(state: AgentState) -> bool:
    """계획 안에서는 같은 단계, 계획 밖에서는 같은 도구의 새 근거를 확인한다."""
    plan = state.get("plan", [])
    pending = set()
    for message in state["messages"]:
        if not isinstance(message, ToolMessage) or message.status != "success":
            continue
        if message.response_metadata.get("7c_skip") == ToolOutcome.UNKNOWN:
            index = message.response_metadata.get("7c_step")
            if index is None:
                pending.add(message.name)
            elif not (
                type(index) is int
                and 0 <= index < len(plan)
                and plan[index]["outcome"] == "succeeded"
                and "observed_at" in plan[index]
            ):
                return True
        elif message.response_metadata.get("read_outcome") == ToolOutcome.SUCCEEDED:
            pending.discard(message.name)
    return bool(pending)


@dataclass(frozen=True)
class Review:
    guidance: str
    repair: bool


def review(
    state: AgentState,
    specs: dict[str, ToolSpec],
    trace: RunTrace,
    *,
    budget: bool,
    prompting: bool = False,
    replan_budget: bool = True,
) -> Review | None:
    """모델이 만든 목표 문장 대신 서버가 확인한 단계 번호·의존성·결과만 사용한다."""
    plan = state.get("plan", [])
    if not plan or any(
        a["outcome"] in ("unknown", "partial", "rejected", "expired")
        for a in state.get("attempts", [])
    ):
        return None
    causes = {}
    ready = []
    alternatives = {}
    for i, step in enumerate(plan, 1):
        spec = specs.get(step["tool"])
        if spec is None or spec.needs_approval:
            continue
        ref = str(i)
        outcome = step["outcome"]
        if outcome == "succeeded":
            causes[ref] = ReadCause.MET
        elif planner.select(plan, step["tool"]) != i - 1:
            causes[ref] = ReadCause.PREREQUISITE
        elif outcome == "pending":
            causes[ref] = ReadCause.OMITTED
            ready.append(ref)
        elif outcome in ("failed", "duplicate"):
            cause = (
                ReadCause.READ_FAILED if outcome == "failed" else ReadCause.INSUFFICIENT_EVIDENCE
            )
            causes[ref] = cause
            # 제안은 기존 plan_task를 통해서만 수정한다. 등록 도구와 승인 경계를 다시 검사한다.
            alternatives[ref] = (cause,)
        else:
            causes[ref] = ReadCause.RESULT_UNKNOWN
    if not causes:
        return None

    basis = _basis(trace, state)
    verified = tuple(k for k, v in causes.items() if v == ReadCause.MET)
    proposal = decide(
        ReadSnapshot(
            basis=basis,
            required=tuple(causes),
            verified=verified,
            unavailable=tuple(k for k in causes if k not in ready and k not in verified),
            requested=tuple(ready) if budget else (),
            model_available=budget,
        )
    )
    # 보완 기회는 예약할 때 차감된다. 해당 프롬프트를 만들 때만 이번 한 건을 반영한다.
    used = state.get("plan_repairs", 0)
    reserved = prompting and state.get("retry_plan", False)
    retry = budget and replan_budget and used - int(reserved) < ReadLimits().max_replans
    assessment = review_reads(basis, causes, alternatives, budget_available=retry, stopped=None)
    trace.log.event("decision_7c", "completed")
    # 쓰기·승인과 그 선행 조건의 보완은 기존 계획기가 계속 담당한다.
    action = any(
        specs[s["tool"]].needs_approval and planner.ready(plan, s)
        for s in plan
        if s["tool"] in specs
    )
    if proposal.kind == "read":
        numbers = ", ".join(proposal.evidence_refs)
        hint = f"지금 가능한 조회 단계는 {numbers}입니다. 확인한 단계는 재사용하세요."
        if assessment.action == "verify":
            hint += " 미확인 결과를 성공으로 간주하지 마세요."
        return Review(hint, True)
    if assessment.action == "verify":
        return Review("조회 결과가 미확인입니다. 성공으로 간주하지 마세요.", action)
    if assessment.action == "replan":
        numbers = ", ".join(assessment.targets)
        return Review(
            f"조회 단계 {numbers}의 근거가 부족합니다. 확인한 단계는 유지하고 "
            "허용된 대안이 있으면 plan_task로 미완료 단계만 수정하세요.",
            True,
        )
    if assessment.action == "complete":
        return Review(
            "조회 단계를 모두 확인했습니다. 남은 변경에는 기존 승인이 필요합니다.", action
        )
    return Review("선행 조건과 한도를 지키고 미확인 항목을 구분하세요.", action)
