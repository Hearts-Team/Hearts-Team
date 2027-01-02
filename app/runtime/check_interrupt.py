"""동일한 LangGraph 스냅샷에서 확인 실행의 중단과 미응답 호출을 대조한다."""

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langgraph.types import StateSnapshot

from app.contracts import Approval, ApprovalStatus, Clarification, ClarificationAnswer, TimeWindow

from .check_approval import SavedCandidate
from .check_selection import CheckSelection
from .clarification import CHECK_TEXT_TITLE, CheckQuestionInput, ask_check_user
from .state import AgentState
from .steps import pending_calls

if TYPE_CHECKING:
    from .check_execution import CheckExecution

FOLLOW_UP_TOOLS = {"propose_alternative", "update_booking_calendar"}


@dataclass(frozen=True)
class CheckInterrupt:
    selection: CheckSelection
    interrupt_id: str
    call_id: str
    approval: Approval | None = None
    clarification: Clarification | None = None
    candidate: SavedCandidate | None = None


@dataclass(frozen=True)
class CheckDiscard:
    """서버가 조건 변경으로 폐기한 승인 중단. 승인 결정으로 해석하지 않는다."""

    approval_id: UUID
    interrupt_id: str
    call_id: str
    transition_id: UUID

    def receipt(self) -> dict[str, str]:
        return {
            "approval_id": str(self.approval_id),
            "interrupt_id": self.interrupt_id,
            "call_id": self.call_id,
            "transition_id": str(self.transition_id),
        }

    def response(self) -> ToolMessage:
        # LangGraph가 같은 전이의 응답을 중복 추가하지 않게 메시지 ID도 한 번만 정한다.
        return ToolMessage(
            "조건이 바뀌어 실행하지 않았습니다. 이전 제안은 폐기됐습니다. "
            "대상과 가능 시간을 다시 조회한 뒤 필요한 경우 새 승인을 요청하세요.",
            id=str(uuid5(self.transition_id, "discard")),
            tool_call_id=self.call_id,
            name="propose_booking",
        )


def discard_consumed(snapshot: StateSnapshot, run_id: UUID, discard: CheckDiscard) -> bool:
    """폐기 전의 정확한 중단이거나, 같은 미실행 응답이 그래프에 한 번 저장되어야 한다."""
    try:
        state = snapshot.values
        if state.get("check_discard") != discard.receipt():
            stop = read_interrupt(snapshot, run_id)
            if (
                not stop.approval
                or stop.approval.approval_id != discard.approval_id
                or stop.interrupt_id != discard.interrupt_id
                or stop.call_id != discard.call_id
            ):
                raise ValueError
            return False

        current = CheckSelection.model_validate(state["check_selection"])
        expected = discard.response()
        messages = state["messages"]
        (index,) = [i for i, m in enumerate(messages) if m.id == expected.id]
        # 같은 호출 ID가 이후 턴에서 재사용돼도 원래 제안에만 응답해야 한다.
        _pending_call(
            {**state, "messages": messages[:index], "check_call_id": discard.call_id}, "approve"
        )
        if (
            snapshot.config["configurable"]["thread_id"] != str(run_id)
            or not current.binding
            or current.binding.run_id != run_id
            or messages[index] != expected
            or (index + 1 < len(messages) and not isinstance(messages[index + 1], AIMessage))
            or ("execute" in snapshot.next and not state.get("check_approved"))
            or any(pause.id == discard.interrupt_id for pause in snapshot.interrupts)
            or (state.get("approval") or {}).get("approval_id") == str(discard.approval_id)
        ):
            raise ValueError
        return True
    except (AttributeError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        raise ValueError("폐기한 승인과 중단 또는 미실행 응답이 다릅니다.") from None


@dataclass(frozen=True)
class CheckReply:
    """실행 행에서 답변과 함께 읽은 원래 질문과 중단 위치."""

    interrupt_id: str
    call_id: str
    question: Clarification

    def receipt(self, answer: ClarificationAnswer) -> dict[str, str | None]:
        return {
            "interrupt_id": self.interrupt_id,
            "call_id": self.call_id,
            "question_id": str(self.question.question_id),
            "option_id": answer.option_id,
        }


def reply_consumed(
    snapshot: StateSnapshot,
    run_id: UUID,
    answer: ClarificationAnswer,
    selection: CheckSelection,
    reply: CheckReply,
) -> bool:
    """같은 중단이면 재개하고, clarify가 이미 처리한 답변이면 다시 전달하지 않는다."""
    try:
        state = snapshot.values
        pending = reply.question.model_copy(update={"status": "pending"})
        pending.resolve(answer)
        if reply.question.status != "answered" or not reply.interrupt_id or not reply.call_id:
            raise ValueError
        if state.get("check_reply") != reply.receipt(answer):
            stop = read_interrupt(snapshot, run_id)
            if (
                stop.interrupt_id != reply.interrupt_id
                or stop.call_id != reply.call_id
                or stop.clarification != pending
                or stop.selection.answered(answer) != selection
            ):
                raise ValueError
            return False

        current = CheckSelection.model_validate(state["check_selection"])
        if (
            snapshot.config["configurable"]["thread_id"] != str(run_id)
            or not current.binding
            or current.binding.run_id != run_id
            or current.binding != selection.binding
            or current.account != selection.account
            or current.target != selection.target
            or current.question_id == answer.question_id
            or not any(
                isinstance(m, ToolMessage)
                and m.name == ask_check_user.name
                and m.tool_call_id == reply.call_id
                for m in state["messages"]
            )
            or ("execute" in snapshot.next and not state.get("check_approved"))
            or any(pause.id == reply.interrupt_id for pause in snapshot.interrupts)
        ):
            raise ValueError
        return True
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("저장한 답변을 원래 중단 또는 처리 기록과 대조할 수 없습니다.") from None


def _pending_call(state: AgentState, node: str) -> ToolCall:
    # 질문은 같은 턴의 제안보다 우선한다. 나머지 호출은 clarify가 재개될 때 보류한다.
    for replies, message in enumerate(reversed(state["messages"])):
        if isinstance(message, AIMessage):
            calls = message.tool_calls
            break
        if not isinstance(message, ToolMessage):
            raise ValueError
    else:
        raise ValueError
    ids = [call["id"] for call in calls]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValueError
    pending = pending_calls(state)
    if len(calls) != len(pending) + replies:
        raise ValueError
    question = next((c for c in calls if c["name"] == ask_check_user.name), None)
    if node == "clarify":
        if not question or pending != calls:
            raise ValueError
        selected = question
    else:
        # 승인 대기에서는 첫 제안 이외의 호출에 이미 보류 응답이 있어야 한다.
        selected = next(
            c for c in calls if c["name"] == "propose_booking" or c["name"] in FOLLOW_UP_TOOLS
        )
        if question or pending != [selected]:
            raise ValueError
    if not isinstance(selected["id"], str) or selected["id"] != state["check_call_id"]:
        raise ValueError
    return selected


def approval_receipt(execution: "CheckExecution") -> dict[str, str]:
    """승인 결정의 출처만 남긴다. 후속 질문을 재개해도 첫 승인으로 되돌아가지 않는다."""
    return approval_reference(
        execution.decision, execution.candidate, execution.interrupt_id, execution.call_id
    )


def approval_reference(
    decision: Approval, candidate: SavedCandidate, interrupt_id: str, call_id: str
) -> dict[str, str]:
    """종료 그래프를 대조할 때는 실행 제공자나 연락처를 다시 열지 않는다."""
    if decision.status != ApprovalStatus.APPROVED:
        raise ValueError("실행을 허용한 결정이 아닙니다.")
    return {
        "approval_id": str(decision.approval_id),
        "operation_id": str(decision.action.operation_id),
        "tool_name": decision.action.tool_name,
        "interrupt_id": interrupt_id,
        "call_id": call_id,
        "view_version": str(candidate.view.view_version),
    }


def _check_proposal(state: AgentState, call: ToolCall, candidate: SavedCandidate) -> None:
    view = candidate.view
    previous = state.get("check_approved")
    if view.reason in ("initial", "changed"):
        discarded = state.get("check_discard")
        if (
            previous
            or candidate.previous_approval_id
            != (UUID(discarded["approval_id"]) if discarded else None)
            or call["name"] != "propose_booking"
            or call["args"] != {"option": view.allowed_options[-1]}
        ):
            raise ValueError
        return

    if not previous or (
        str(candidate.previous_approval_id) != previous["approval_id"]
        or view.view_version <= int(previous["view_version"])
    ):
        raise ValueError
    same_operation = str(candidate.operation_id) == previous["operation_id"]
    if view.reason == "reconfirm":
        if (
            not same_operation
            or call["id"] != previous["call_id"]
            or call["name"] != previous["tool_name"]
        ):
            raise ValueError
        # 원래 모델 제안에 두 선택지가 있어도 재확인은 사용자가 선택한 하나로 좁힌다.
        if call["name"] == "propose_booking":
            if call["args"] not in (
                {"option": view.allowed_options[-1]},
                {"option": "confirm_within_limits"},
            ):
                raise ValueError
            return
    elif same_operation:
        raise ValueError
    if (
        call["name"] != "propose_alternative"
        or set(call["args"]) != {"start", "end"}
        or view.approval.allowed_windows != (TimeWindow.model_validate(call["args"]),)
    ):
        raise ValueError


def read_interrupt(snapshot: StateSnapshot, run_id: UUID) -> CheckInterrupt:
    """중단 직후와 재기동 시 같은 검사를 한다. 불일치한 기록의 원문은 노출하지 않는다."""
    try:
        (node,) = snapshot.next
        (task,) = snapshot.tasks
        (pause,) = snapshot.interrupts
        state = snapshot.values
        selection = CheckSelection.model_validate(state["check_selection"])
        if (
            snapshot.config["configurable"]["thread_id"] != str(run_id)
            or not selection.binding
            or selection.binding.run_id != run_id
            or node not in ("clarify", "approve")
            or task.name != node
            or task.error is not None
            or task.result is not None
            or task.interrupts != (pause,)
            or not isinstance(pause.id, str)
            or not pause.id.strip()
            or state.get("failure")
            or state.get("authorized_request_ref") is not None
        ):
            raise ValueError
        call = _pending_call(state, node)
        if node == "clarify":
            question = Clarification.model_validate(state["clarification"])
            args = CheckQuestionInput.model_validate(call["args"])
            if (
                state.get("approval") is not None
                or state.get("check_candidate") is not None
                or selection.candidate_id is not None
                or selection.target_key is not None
                or pause.value != state["clarification"]
                or question.status != "pending"
                or not selection.matches(question)
                or args.candidate_refs != selection.refs
                # 구 버전은 질문 원문을 저장했다. 원래 중단만 복원하고 공개 시 제목을 교체한다.
                or (
                    not selection.choices
                    and question.preview.title not in (CHECK_TEXT_TITLE, args.question.strip())
                )
            ):
                raise ValueError
            return CheckInterrupt(selection, pause.id, call["id"], clarification=question)

        approval = Approval.model_validate(state["approval"])
        candidate = SavedCandidate.model_validate(state["check_candidate"])
        if (
            state.get("clarification") is not None
            or selection.question_id is not None
            or selection.choices
            or selection.option_ids
            or approval.preview is not None
            or pause.value != state["approval"]
            or state.get("requested") != [call["name"]]
            or call["name"] != approval.action.tool_name
        ):
            raise ValueError
        _check_proposal(state, call, candidate)
        candidate.validate_for(approval, selection, candidate.view.view_version)
        return CheckInterrupt(
            selection, pause.id, call["id"], approval=approval, candidate=candidate
        )
    except (AttributeError, IndexError, KeyError, StopIteration, TypeError, ValueError):
        raise ValueError("저장된 확인 대기와 원래 호출을 대조할 수 없습니다.") from None
