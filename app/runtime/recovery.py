"""승인된 변경을 재전송하지 않고 저장 기록과 원본으로 확인한다."""

from collections.abc import Awaitable, Callable

from app.contracts import Action, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import (
    ActionConflict,
    ChangeVerifier,
    OperationStore,
    StoredOperation,
)
from app.contracts.operations import ResourceReadError

type ProofCheck = Callable[[Action, Verification], bool]
type ReadAllowed = Callable[[], bool | Awaitable[bool]]


async def _check_read(read_allowed: ReadAllowed | None) -> None:
    if read_allowed is None:
        return
    allowed = read_allowed()
    if isinstance(allowed, Awaitable):
        allowed = await allowed
    if allowed is not True:
        raise TimeoutError("재조회 선점 기한이 지났습니다.")


def _saved_proof(action: Action, saved: StoredOperation | None, proof: ProofCheck | None) -> bool:
    # 계정 조회 대기 중에 미래 응답이 유효해지는 일이 없도록 수신 시점에 판정한다.
    return (
        isinstance(saved, Verification)
        and saved.operation_id == action.operation_id
        and saved.verdict == Verdict.APPLIED
        and (proof is None or proof(action, saved))
    )


def unknown(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.UNKNOWN,
        error="변경 여부를 확인하지 못했습니다. 다시 실행하지 않습니다.",
    )


async def recover_change(
    action: Action,
    store: OperationStore,
    calendar: ChangeVerifier,
    *,
    require_proof: bool = False,
    proof: ProofCheck | None = None,
    read_allowed: ReadAllowed | None = None,
) -> ToolResult:
    """서버 복원과 응답 유실 시 공통 경로. 선점도 변경도 하지 않는다."""
    action = action.model_copy(deep=True)
    await _check_read(read_allowed)
    saved = await store.lookup(action)
    if saved is None:
        return unknown(action)
    return await resolve_change(
        action,
        saved,
        store,
        calendar,
        require_proof=require_proof,
        proof=proof,
        read_allowed=read_allowed,
    )


async def resolve_change(
    action: Action,
    saved: StoredOperation,
    store: OperationStore,
    calendar: ChangeVerifier,
    *,
    require_proof: bool = False,
    proof: ProofCheck | None = None,
    read_allowed: ReadAllowed | None = None,
) -> ToolResult:
    """이미 확인한 상태는 재사용하고 불확실한 상태만 원본과 대조한다."""
    matches = _saved_proof(action, saved, proof)
    await _check_read(read_allowed)
    # 이전 제공자가 원본 대조 전에 성공 응답을 저장했을 수 있다. 이미 확정한
    # 기록을 덮어쓸 수 없으므로 이 경우에는 복구할 때마다 다시 원본을 확인한다.
    response_only = False
    if saved != "in_progress":
        if saved.operation_id != action.operation_id:
            raise ActionConflict("저장된 작업이 일치하지 않습니다.")
        if isinstance(saved, ToolResult) and saved.outcome != ToolOutcome.UNKNOWN:
            if (not require_proof and proof is None) or saved.outcome == ToolOutcome.FAILED:
                return ToolResult(operation_id=action.operation_id, outcome=saved.outcome)
            response_only = True
        if isinstance(saved, Verification) and saved.verdict == Verdict.APPLIED:
            if matches:
                return _matched(action)
            response_only = True

    try:
        check = await calendar.verify(action.model_copy(deep=True))
    except ResourceReadError as exc:
        # 종료 후 재조회에서는 권한·대상 상실을 일시 장애와 구분해 다음 읽기를 멈춘다.
        if read_allowed is not None and exc.code in ("revoked", "not_found"):
            raise
        return unknown(action)
    except (TimeoutError, ConnectionError):
        return unknown(action)
    if check.operation_id != action.operation_id:
        raise ActionConflict("검증한 작업이 일치하지 않습니다.")
    if check.verdict == Verdict.APPLIED and proof is not None and not proof(action, check):
        # 대상별 필수 증거가 없는 성공을 Memory에서 확정하지 않는다.
        check = check.model_copy(update={"verdict": Verdict.UNKNOWN})
    # 증거는 저장소에만 남긴다. 원래 요청이 늦게 반영될 수 있으므로
    # 현재 미반영이라는 관찰만으로 실패를 확정하거나 실행권을 풀지 않는다.
    await _check_read(read_allowed)
    if (
        read_allowed is not None
        and not response_only
        and isinstance(saved, Verification)
        and check.checked_at <= saved.checked_at
    ):
        # 같은 시각의 모순 또는 역행한 관측으로 기존 근거를 덮지 않는다.
        return unknown(action)
    if not response_only:
        try:
            await store.record_verification(action, check)
        except ActionConflict:
            applied = await concurrent_confirmation(
                action,
                store,
                proof=proof,
                observed=check if read_allowed is not None else None,
                read_allowed=read_allowed,
            )
            if applied:
                return applied
            raise
    return _matched(action) if check.verdict == Verdict.APPLIED else unknown(action)


async def concurrent_confirmation(
    action: Action,
    store: OperationStore,
    *,
    proof: ProofCheck | None = None,
    observed: Verification | None = None,
    read_allowed: ReadAllowed | None = None,
) -> ToolResult | None:
    """같은 작업의 선행 확정만 대조한다. 다른 충돌은 전파한다."""
    await _check_read(read_allowed)
    saved = await store.lookup(action)
    matches = _saved_proof(action, saved, proof)
    await _check_read(read_allowed)
    if (
        observed is not None
        and proof is not None
        and isinstance(saved, ToolResult)
        and saved.operation_id == action.operation_id == observed.operation_id
        and saved.outcome == ToolOutcome.SUCCEEDED
    ):
        # 최초 응답이 먼저 기록됐다. 그 요약은 보존하고 이번 원본 대조로만 반영을 판단한다.
        if observed.verdict == Verdict.APPLIED and proof(action, observed):
            return _matched(action)
        return unknown(action)
    if isinstance(saved, Verification) and saved.operation_id == action.operation_id:
        if saved.verdict == Verdict.APPLIED:
            return _matched(action) if matches else unknown(action)
        if observed is not None and saved.checked_at >= observed.checked_at:
            return unknown(action)
    return None


def _matched(action: Action) -> ToolResult:
    return ToolResult(
        operation_id=action.operation_id,
        outcome=ToolOutcome.SUCCEEDED,
        data={"target_matches": True},
    )
