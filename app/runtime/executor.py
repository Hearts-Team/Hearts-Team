"""승인된 일정 변경의 실행권을 확인하고 최초 호출만 Integration으로 보낸다."""

from app.contracts import Action, ToolResult
from app.contracts.interfaces import (
    ActionConflict,
    CalendarIntegration,
    ExecutionClaim,
    OperationStore,
)

from .recovery import resolve_change, unknown


async def execute_change(
    action: Action, store: OperationStore, calendar: CalendarIntegration
) -> ToolResult:
    """승인 도구에서만 호출한다. 승인 여부는 AgentRuntime._execute가 검사한다."""
    if action.scope.account_id is None or not (action.expected_revision or "").strip():
        raise ValueError("변경할 계정이나 기준 버전이 없습니다.")
    claim = await store.try_claim(action)
    if claim == "in_progress":
        return unknown(action)
    if not isinstance(claim, ExecutionClaim):
        return await resolve_change(action, claim, store, calendar)
    if claim.operation_id != action.operation_id:
        raise ActionConflict("다른 작업의 실행권입니다.")

    try:
        result = await calendar.update(action)
    except (TimeoutError, ConnectionError):
        result = unknown(action)
    if result.operation_id != action.operation_id:
        raise ActionConflict("다른 작업의 변경 결과입니다.")
    # 원본 일정과 외부 오류 본문을 모델에 보내거나 실행 기록에 복사하지 않는다.
    summary = ToolResult(operation_id=action.operation_id, outcome=result.outcome)
    await store.record_result(claim, summary)
    return await resolve_change(action, summary, store, calendar)
