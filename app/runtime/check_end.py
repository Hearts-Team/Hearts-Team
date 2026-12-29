"""검증한 판정, 공개 기한, 후속 인계와 읽기 요청을 하나의 종료 기록으로 만든다."""

from datetime import datetime, timedelta

from app.contracts import PushNotification, TaskStatus, ToolOutcome

from .check_results import Projection, project_result
from .check_state import CheckReason, CheckRef, ClosedCheck, ExecutionState, ResultRecheck


def _recheck(
    state: CheckRef, expires_at: datetime, closed_at: datetime | None
) -> ResultRecheck | None:
    execution = state.execution
    if not execution:
        return None
    for kind in ("calendar", "phone"):
        step = getattr(execution, kind)
        if not step or not step.entered_at:
            continue
        if (
            not step.recheck
            or (kind == "phone" and execution.blocked == "phone_unverified")
            or step.dispatch == "not_sent"
            or step.outcome not in (ToolOutcome.UNKNOWN, None)
            or (step.evidence and step.evidence.report == "final")
        ):
            return None
        policy = step.recheck
        until = min(expires_at, policy.available_until)
        last = step.observed_at or step.entered_at
        if kind == "phone" and step.reads and closed_at:
            # 선점 저장 뒤 원본 조회가 늦게 끝나도 마지막 조회와의 간격을 보장한다.
            last = max(last, closed_at)
        first = (
            until
            if policy.min_interval_seconds >= (until - last).total_seconds()
            else last + timedelta(seconds=policy.min_interval_seconds)
        )
        stopped = None
        if first >= until:
            stopped = "expired"
        elif policy.max_attempts <= step.reads:
            stopped = "exhausted"
        return ResultRecheck(
            kind=kind,
            operation_id=step.action.operation_id,
            next_at=min(first, until),
            stopped=stopped,
            until=until,
            attempts=step.reads,
        )
    return None


def _fields(projection: Projection) -> dict:
    return {
        "status": projection.result.status,
        "result": projection.result,
        "booking_result": projection.booking,
        "result_preview": projection.preview,
        "missing": projection.missing,
        "resolve": projection.resolve,
    }


def build_closed_check(
    state: CheckRef,
    status: TaskStatus,
    reason: CheckReason | None,
    *,
    view_version: int,
    expires_at: datetime,
    closed_at: datetime | None = None,
) -> ClosedCheck:
    """같은 종료 시도에서 전이 ID와 최초 내용 비교값은 한 번만 만든다."""
    projection = project_result(state, status, reason)
    return ClosedCheck(
        **state.model_dump(include=set(CheckRef.model_fields)),
        **_fields(projection),
        format_version=2,
        closure_id=state.transition_id,
        first_result_digest=projection.digest(),
        reason=reason,
        view_version=view_version,
        expires_at=expires_at,
        result_notice=PushNotification(
            kind="result", reference_id=state.run_id, expires_at=expires_at
        ),
        recheck=_recheck(state, expires_at, closed_at),
    )


def refresh_result(
    closed: ClosedCheck,
    execution: ExecutionState,
    recheck: ResultRecheck,
) -> ClosedCheck:
    """늦은 사실은 버전만 갱신한다. 원래 업무를 다시 열거나 취소를 되돌리지 않는다."""
    state = closed.model_copy(update={"execution": execution, "recheck": recheck})
    projection = project_result(state, closed.status, closed.reason)
    changed = (projection.result, projection.booking, projection.preview) != (
        closed.result,
        closed.booking_result,
        closed.result_preview,
    )
    return state.model_copy(
        update={
            **_fields(projection),
            "result_version": closed.result_version + changed,
            "view_version": closed.view_version + changed,
        }
    )


def confirmed_close(expected: ClosedCheck, body: dict | None) -> ClosedCheck | None:
    """정리·재조회가 먼저 진행됐어도 최초 종료가 같을 때만 최신 판정을 채택한다."""
    if not body or "closed_check" not in body:
        return None
    saved = ClosedCheck.model_validate(body["closed_check"])
    if (
        expected.closure_id
        and expected.closure_id == saved.closure_id
        and expected.first_result_digest == saved.first_result_digest
        and expected.run_id == saved.run_id
        and expected.model_mode == saved.model_mode
        and expected.scope == saved.scope
        and expected.access == saved.access
        and expected.request_id == saved.request_id
        and expected.problem_key == saved.problem_key
        and expected.expires_at == saved.expires_at
        and expected.reason == saved.reason
        and expected.decision == saved.decision
        and expected.discards == saved.discards
        and expected.task_id == saved.task_id
        and expected.proposal_id == saved.proposal_id
        and expected.version <= saved.version
        and expected.result_version <= saved.result_version
        and (
            saved.result_version > expected.result_version
            or (
                saved.result == expected.result
                and saved.booking_result == expected.booking_result
                and saved.result_preview == expected.result_preview
            )
        )
    ):
        return saved
    return None
