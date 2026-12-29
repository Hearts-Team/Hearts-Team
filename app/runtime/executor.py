"""승인한 원본 변경의 최초 선점자만 Integration으로 보낸다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import httpx

from app.contracts import Action, Scope, ToolOutcome, ToolResult
from app.contracts.interfaces import (
    ActionConflict,
    ChangeVerifier,
    DispatchGate,
    ExecutionClaim,
    GuardedWriter,
    OperationStore,
    TargetReader,
    VersionedChange,
)
from app.contracts.operations import DispatchState
from app.core.approval import ChangeBlocked, check_change
from app.core.run_access import AccessRevoked, AccessUnavailable, require_access

from .recovery import (
    ProofCheck,
    ReadAllowed,
    concurrent_confirmation,
    recover_change,
    resolve_change,
    unknown,
)

# 전송 중 응답 유실 가능성이 있는 오류만 다룬다. 요청 구성 오류와 응답 상태는 제외한다.
TRANSPORT_ERRORS = (
    TimeoutError,
    ConnectionError,
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.ProxyError,
    httpx.RemoteProtocolError,
)


async def execute_change(
    action: Action, store: OperationStore, calendar: VersionedChange
) -> ToolResult:
    """승인 도구에서만 호출한다. 승인 여부는 AgentRuntime._execute가 검사한다."""
    return await _execute_once(action, store, calendar.update, calendar)


@dataclass(frozen=True, kw_only=True)
class ResourceActions[Query, Snapshot]:
    """조건부 쓰기와 원본 재확인이 필요한 도구의 GuardedAction 구현.

    target_ref는 승인에 고정한 대상만 읽는다. 재조회로 대상을 다시 선택하지 않는다.
    조회·쓰기·검증은 한 제공자가 맡거나 서로 다른 구현을 주입할 수 있다.
    """

    reader: TargetReader[Query, Snapshot]
    writer: GuardedWriter
    verifier: ChangeVerifier
    store: OperationStore
    target_ref: Callable[[Action], str]
    send_deadline: Callable[[Action], Awaitable[datetime | None]] | None = None
    proof: ProofCheck | None = None
    read_allowed: ReadAllowed | None = None
    record_dispatch: Callable[[DispatchState], None] | None = None

    async def assess(self, scope: Scope, requirements: Query) -> Snapshot:
        return await self.reader.inspect_target(scope, requirements)

    async def invoke(self, action: Action, *, gate: DispatchGate) -> ToolResult:
        expected = self.target_ref(action.model_copy(deep=True))
        if not expected.strip():
            raise ValueError("승인된 원본 대상이 필요합니다.")

        async def send(current: Action) -> ToolResult:
            before = gate.send_before
            if self.send_deadline is not None:
                before = await self.send_deadline(current.model_copy(deep=True))
            if before is None:
                if self.record_dispatch:
                    self.record_dispatch("not_sent")
                return ToolResult(operation_id=current.operation_id, outcome=ToolOutcome.FAILED)
            await require_access()
            check_change(current)
            dispatch = await self.writer.update_guarded(
                current,
                expected_target_ref=expected,
                gate=DispatchGate(send_before=min(before, gate.send_before), stopped=gate.stopped),
            )
            if dispatch.result.operation_id != current.operation_id:
                raise ActionConflict("다른 작업의 전송 결과입니다.")
            if self.record_dispatch:
                self.record_dispatch(dispatch.dispatch)
            return dispatch.for_record(current)

        return await _execute_once(
            action,
            self.store,
            send,
            self.verifier,
            require_proof=True,
            proof=self.proof,
            read_allowed=self.read_allowed,
        )

    async def recover(self, action: Action) -> ToolResult:
        return await recover_change(
            action,
            self.store,
            self.verifier,
            require_proof=True,
            proof=self.proof,
            read_allowed=self.read_allowed,
        )


async def _execute_once(
    action: Action,
    store: OperationStore,
    send: Callable[[Action], Awaitable[ToolResult]],
    verifier: ChangeVerifier,
    *,
    require_proof: bool = False,
    proof: ProofCheck | None = None,
    read_allowed: ReadAllowed | None = None,
) -> ToolResult:
    if action.scope.account_id is None or not (action.expected_revision or "").strip():
        raise ValueError("변경할 계정이나 기준 버전이 없습니다.")
    action = action.model_copy(deep=True)
    await require_access()
    check_change(action)
    claim = await store.try_claim(action)
    if claim == "in_progress":
        return unknown(action)
    if not isinstance(claim, ExecutionClaim):
        return await resolve_change(
            action,
            claim,
            store,
            verifier,
            require_proof=require_proof,
            proof=proof,
            read_allowed=read_allowed,
        )
    if claim.operation_id != action.operation_id:
        raise ActionConflict("다른 작업의 실행권입니다.")

    try:
        await require_access()
        check_change(action)
        result = await send(action.model_copy(deep=True))
    except (ChangeBlocked, AccessRevoked, AccessUnavailable):
        await store.record_result(
            claim, ToolResult(operation_id=claim.operation_id, outcome=ToolOutcome.FAILED)
        )
        raise
    except TRANSPORT_ERRORS:
        result = unknown(action)
    if result.operation_id != action.operation_id:
        raise ActionConflict("다른 작업의 변경 결과입니다.")
    # 원본과 외부 오류 본문을 모델에 보내거나 실행 기록에 복사하지 않는다.
    outcome = result.outcome
    if (require_proof or proof is not None) and outcome == ToolOutcome.SUCCEEDED:
        # 선점자의 제출권만 소비한다. 원본 확인을 마칠 때까지 성공으로 고정하지 않는다.
        outcome = ToolOutcome.UNKNOWN
    summary = ToolResult(operation_id=action.operation_id, outcome=outcome)
    try:
        await store.record_result(claim, summary)
    except ActionConflict:
        if applied := await concurrent_confirmation(
            action, store, proof=proof, read_allowed=read_allowed
        ):
            return applied
        raise
    # 전송부가 확인한 실패(기한 만료로 인한 미전송 포함)는 원본 조회가 필요 없다.
    if summary.outcome == ToolOutcome.FAILED:
        return summary
    return await resolve_change(
        action,
        summary,
        store,
        verifier,
        require_proof=require_proof,
        proof=proof,
        read_allowed=read_allowed,
    )
