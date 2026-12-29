"""기기가 대화에 첨부한 선택을 사용자가 다시 확인한 경우에만 개인 기억에 반영한다."""

from collections.abc import Callable
from datetime import datetime
from typing import Annotated
from uuid import UUID

from langchain_core.tools import InjectedToolArg, tool
from pydantic import StrictBool

from app.contracts import (
    Action,
    ApprovalField,
    ApprovalPreview,
    Clarification,
    ClarificationAnswer,
    PreferenceAnswer,
    Task,
    TaskSource,
    ToolOutcome,
    ToolResult,
)
from app.contracts._base import Contract
from app.contracts.interfaces import ActionConflict, Arguments, ToolSpec
from app.core.approval import check_change
from app.core.run_access import require_access
from app.core.usage import active_usage
from app.memory.conversation import enabled
from app.memory.extraction import SEOUL, judge
from app.memory.personalization import (
    QUESTIONS,
    AnswerChanged,
    PreferenceReason,
    UnknownAnswer,
    answer_is_current,
    check_reason,
    reason_receipt,
    remember_answer,
    remember_reason,
    valid_reason,
)
from app.memory.store import MemoryStore

from .checkpoint import Storage

_PREFIX = "관련 선호(참고용, 현재 요청 우선)\n"
RULES = """관련 선호는 기기에서 붙인 참고 정보다. 현재 요청을 우선하고 선호를 자동 저장하지 않는다.
사용자가 기억을 원할 때만 remember_preference로 첨부된 선택 한 건을 다시 확인받는다.
choice에는 ' — ' 뒤의 선택 문구를 그대로 쓴다. 선택만 저장할 수 있고 이유는 선택 사항이다.
사용자가 이유도 남기려 하면 ask_user의 직접 입력으로 해당 선택의 이유만 묻는다.
직전 직접 답변이 그 이유일 때만 include_reason=true를 쓴다. 답변은 저장 승인이 아니다.
기기에서 선택한 시각이나 보상은 알 수 없다. 저장 결과는 도구가 확인한 범위에서만 안내한다."""


def has_preference_block(text: str) -> bool:
    """알 수 없는 선택이 섞여도 기기의 참고 정보는 대화 자동 추출에서 제외한다."""
    return text.startswith(_PREFIX)


def deletion_message(text: str) -> str | None:
    """선호가 첨부된 요청은 본문에서만 삭제 지시를 찾는다. 본문이 없으면 빈 문자열이다."""
    return text.partition("\n\n")[2] if has_preference_block(text) else None


def _choices(text: str) -> dict[str, tuple[UUID, str]]:
    # DailyProfile.personalized는 본문까지 합쳐 1,000자를 넘으면 접두부를 생략한다.
    if not has_preference_block(text) or len(text) > 1000:
        return {}
    block, _, message = text.removeprefix(_PREFIX).partition("\n\n")
    if not message.strip():
        return {}
    selected = {}
    seen = set()
    for line in block.split("\n"):
        topic, _, label = line.partition(" — ")
        matches = [
            (qid, option)
            for qid, (_, options) in QUESTIONS.items()
            for option, choice in options.items()
            if choice == label
        ]
        if not topic or not topic.isprintable() or topic.strip() != topic:
            return {}
        if len(matches) != 1 or matches[0][0] in seen:
            return {}
        seen.add(matches[0][0])
        selected[label] = matches[0]
    return selected


def reply_text(text: str) -> str | None:
    """기기에서 붙인 유효한 선호 한 묶음을 뺀다. 인용이 섞인 답변은 다시 묻는다."""
    if has_preference_block(text):
        if not _choices(text):
            return None
        text = text.partition("\n\n")[2].strip()
    if _PREFIX.strip() in text or "Hearts의 이전 메시지" in text:
        return None
    if any(line.lstrip().startswith(">") for line in text.splitlines()):
        return None
    return text or None


class _Remember(Contract):
    choice: str
    include_reason: StrictBool = False
    confirmed: Annotated[PreferenceAnswer, InjectedToolArg]
    reason: Annotated[str | None, InjectedToolArg]
    action: Annotated[Action, InjectedToolArg]


def preference_specs(
    storage: Storage,
    task: Task,
    now: Callable[[], datetime],
    stopped: Callable[[], bool],
    question: Clarification | None,
    answer: ClarificationAnswer | None,
) -> list[ToolSpec]:
    if not enabled() or task.source != TaskSource.USER or not (choices := _choices(task.goal)):
        return []
    memories = MemoryStore(storage.store, task.scope)

    def prepare(arguments: Arguments) -> Arguments:
        choice = arguments["choice"]
        if not isinstance(choice, str) or choice not in choices:
            raise ValueError("이번 요청에 첨부된 선택 문구를 그대로 지정하세요.")
        reason = None
        if arguments.get("include_reason"):
            if (
                not question
                or question.status != "answered"
                or question.preview.kind != "text"
                or not answer
                or question.question_id != answer.question_id
                or not answer.text
                or not valid_reason(answer.text.strip())
            ):
                raise ValueError("개인정보 없는 160자 이내의 직접 입력 답변이 필요합니다.")
            reason = answer.text.strip()
        qid, option = choices[choice]
        # 기기 응답 시각은 전송되지 않는다. 서버에서 이번 확인을 요청한 시각을 승인안에 고정한다.
        confirmed = PreferenceAnswer(question_id=qid, option_id=option, answered_at=now())
        return {
            "choice": choice,
            "include_reason": reason is not None,
            "confirmed": confirmed.model_dump(mode="json"),
            "reason": reason,
        }

    def checked(action: Action) -> _Remember:
        data = _Remember.model_validate({**action.arguments, "action": action})
        if (
            action.scope != task.scope
            or action.task_id != task.task_id
            or action.tool_name != "remember_preference"
            or choices.get(data.choice) != (data.confirmed.question_id, data.confirmed.option_id)
            or data.include_reason != (data.reason is not None)
            or (data.reason is not None and not valid_reason(data.reason))
        ):
            raise ActionConflict("승인한 선택이나 저장 범위가 다릅니다.")
        return data

    def preview(action: Action) -> ApprovalPreview:
        data = checked(action)
        at = data.confirmed.answered_at.astimezone(SEOUL)
        return ApprovalPreview(
            title="이 선호를 새로 기억할까요?",
            fields=(
                ApprovalField(label="질문", value=QUESTIONS[data.confirmed.question_id][0]),
                ApprovalField(label="선택", value=data.choice),
                ApprovalField(label="선택 이유", value=data.reason or "저장하지 않음"),
                ApprovalField(label="확인 요청 시각", value=f"{at:%Y-%m-%d %H:%M} (한국)"),
            ),
            notice="기기에서 고른 시각은 알 수 없습니다. 이 시각의 새 답으로 기존 선택과 이유를 교체합니다.",
            approve_label="기억하기",
        )

    async def recover(action: Action) -> ToolResult:
        data = checked(action)
        expected = data.confirmed
        if data.include_reason:
            try:
                receipt = await reason_receipt(memories, action.operation_id)
                saved = (
                    receipt.question_id == expected.question_id
                    and receipt.option_id == expected.option_id
                    and receipt.answered_at == expected.answered_at
                )
            except AnswerChanged:
                saved = False
        else:
            saved = await answer_is_current(memories, expected, now=now())
        if not saved:
            return ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.UNKNOWN)
        return ToolResult(
            operation_id=action.operation_id,
            outcome=ToolOutcome.SUCCEEDED,
            data={"choice": data.choice, "reason_saved": data.include_reason},
        )

    @tool(args_schema=_Remember)
    async def remember_preference(
        choice: str,
        include_reason: bool,
        *,
        confirmed: PreferenceAnswer,
        reason: str | None,
        action: Action,
    ) -> ToolResult:
        """첨부된 선택 문구 choice를 별도 승인 후 기억한다. 직전 직접 입력 이유도 저장하려면 include_reason을 켠다."""
        data = checked(action)
        if (choice, include_reason, confirmed, reason) != (
            data.choice,
            data.include_reason,
            data.confirmed,
            data.reason,
        ):
            raise ActionConflict("승인한 선호와 다릅니다.")

        def failed(error: str) -> ToolResult:
            return ToolResult(
                operation_id=action.operation_id, outcome=ToolOutcome.FAILED, error=error
            )

        if stopped() or not enabled():
            return failed("선호 기억 요청을 중단했습니다.")
        existing = await recover(action)
        if existing.outcome == ToolOutcome.SUCCEEDED:
            return existing
        if reason:
            # 비용 한도와 계정별 사용량을 유지하고, 판정 실패로 기존 선택이 지워지지 않게 한다.
            usage = active_usage.get()
            if usage is None:
                return failed("이유를 확인할 수 없어 저장하지 않았습니다.")
            await require_access()
            check_change(action)
            try:
                await check_reason(reason, usage, judge)
            except UnknownAnswer:
                return failed("본인의 일반적인 취향만 저장할 수 있습니다.")
            except Exception:
                return failed("이유를 확인할 수 없어 저장하지 않았습니다.")
        if stopped() or not enabled():
            return failed("선호 기억 요청을 중단했습니다.")

        async def checked_reason(text: str) -> None:
            if text != reason or stopped() or not enabled():
                raise UnknownAnswer

        async def before_write() -> None:
            # 소유자·기억 키 잠금과 원본 조회가 끝난 뒤 선택과 이유 각각의 저장 직전에 검사한다.
            await require_access()
            check_change(action)
            if stopped() or not enabled():
                raise UnknownAnswer

        try:
            await remember_answer(memories, confirmed, now=now(), before_write=before_write)
            if reason:
                body = PreferenceReason(
                    **confirmed.model_dump(),
                    request_id=action.operation_id,
                    agreed=True,
                    reason=reason,
                )
                await remember_reason(memories, body, checked_reason, before_write=before_write)
        except (UnknownAnswer, AnswerChanged):
            if await answer_is_current(memories, confirmed, now=now()):
                return ToolResult(
                    operation_id=action.operation_id,
                    outcome=ToolOutcome.PARTIAL,
                    error="선택만 기억했습니다. 이유는 저장하지 않았습니다.",
                )
            return failed("기존 선택이 바뀌어 저장하지 않았습니다.")
        finally:
            storage.evidence_changed(task.scope)
        return await recover(action)

    return [
        ToolSpec(
            tool=remember_preference,
            needs_approval=True,
            display_name="선호 기억",
            prepare=prepare,
            preview=preview,
            recover=recover,
            retry_on_unknown=False,
        )
    ]
