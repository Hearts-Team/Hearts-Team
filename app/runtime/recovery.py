"""승인된 일정 변경을 재전송하지 않고 저장 기록과 원본으로 확인한다."""

from app.contracts import Action, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import (
    ActionConflict,
    CalendarIntegration,
    OperationStore,
    StoredOperation,
)


def unknown(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.UNKNOWN,
        error="일정 변경 여부를 확인하지 못했습니다. 다시 실행하지 않습니다.",
    )


async def recover_change(
    action: Action, store: OperationStore, calendar: CalendarIntegration
) -> ToolResult:
    """서버 복원과 응답 유실 시 공통 경로. 선점도 변경도 하지 않는다."""
    saved = await store.lookup(action)
    if saved is None:
        return unknown(action)
    return await resolve_change(action, saved, store, calendar)


async def resolve_change(
    action: Action, saved: StoredOperation, store: OperationStore, calendar: CalendarIntegration
) -> ToolResult:
    """이미 확인한 상태는 재사용하고 불확실한 상태만 원본과 대조한다."""
    if saved != "in_progress":
        if saved.operation_id != action.operation_id:
            raise ActionConflict("저장된 작업이 일치하지 않습니다.")
        if isinstance(saved, ToolResult) and saved.outcome != ToolOutcome.UNKNOWN:
            return ToolResult(operation_id=action.operation_id, outcome=saved.outcome)
        if isinstance(saved, Verification) and saved.verdict == Verdict.APPLIED:
            return _matched(action)

    check = await calendar.verify(action)
    if check.operation_id != action.operation_id:
        raise ActionConflict("검증한 작업이 일치하지 않습니다.")
    # 증거는 저장소에만 남긴다. 원래 요청이 늦게 반영될 수 있으므로
    # 현재 미반영이라는 관찰만으로 실패를 확정하거나 실행권을 풀지 않는다.
    await store.record_verification(action, check)
    return _matched(action) if check.verdict == Verdict.APPLIED else unknown(action)


def _matched(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.SUCCEEDED,
        data={"target_matches": True},
    )
