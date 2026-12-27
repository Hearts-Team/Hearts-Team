"""승인된 변경을 재전송하지 않고 저장 기록과 원본으로 확인한다."""

from app.contracts import Action, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import (
    ActionConflict,
    ChangeVerifier,
    OperationStore,
    StoredOperation,
)
from app.contracts.operations import ResourceReadError


def unknown(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.UNKNOWN,
        error="변경 여부를 확인하지 못했습니다. 다시 실행하지 않습니다.",
    )


async def recover_change(
    action: Action, store: OperationStore, calendar: ChangeVerifier, *, require_proof: bool = False
) -> ToolResult:
    """서버 복원과 응답 유실 시 공통 경로. 선점도 변경도 하지 않는다."""
    action = action.model_copy(deep=True)
    saved = await store.lookup(action)
    if saved is None:
        return unknown(action)
    return await resolve_change(action, saved, store, calendar, require_proof=require_proof)


async def resolve_change(
    action: Action,
    saved: StoredOperation,
    store: OperationStore,
    calendar: ChangeVerifier,
    *,
    require_proof: bool = False,
) -> ToolResult:
    """이미 확인한 상태는 재사용하고 불확실한 상태만 원본과 대조한다."""
    # 이전 제공자가 원본 대조 전에 성공 응답을 저장했을 수 있다. 이미 확정한
    # 기록을 덮어쓸 수 없으므로 이 경우에는 복구할 때마다 다시 원본을 확인한다.
    response_only = False
    if saved != "in_progress":
        if saved.operation_id != action.operation_id:
            raise ActionConflict("저장된 작업이 일치하지 않습니다.")
        if isinstance(saved, ToolResult) and saved.outcome != ToolOutcome.UNKNOWN:
            if not require_proof or saved.outcome == ToolOutcome.FAILED:
                return ToolResult(operation_id=action.operation_id, outcome=saved.outcome)
            response_only = True
        if isinstance(saved, Verification) and saved.verdict == Verdict.APPLIED:
            return _matched(action)

    try:
        check = await calendar.verify(action.model_copy(deep=True))
    except (ResourceReadError, TimeoutError, ConnectionError):
        return unknown(action)
    if check.operation_id != action.operation_id:
        raise ActionConflict("검증한 작업이 일치하지 않습니다.")
    # 증거는 저장소에만 남긴다. 원래 요청이 늦게 반영될 수 있으므로
    # 현재 미반영이라는 관찰만으로 실패를 확정하거나 실행권을 풀지 않는다.
    if not response_only:
        try:
            await store.record_verification(action, check)
        except ActionConflict:
            if applied := await concurrent_confirmation(action, store):
                return applied
            raise
    return _matched(action) if check.verdict == Verdict.APPLIED else unknown(action)


async def concurrent_confirmation(action: Action, store: OperationStore) -> ToolResult | None:
    """같은 원본 검증이 먼저 끝난 경우만 경합을 해소한다. 다른 충돌은 전파한다."""
    saved = await store.lookup(action)
    if (
        isinstance(saved, Verification)
        and saved.operation_id == action.operation_id
        and saved.verdict == Verdict.APPLIED
    ):
        return _matched(action)
    return None


def _matched(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.SUCCEEDED,
        data={"target_matches": True},
    )
