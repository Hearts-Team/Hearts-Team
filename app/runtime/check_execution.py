"""제안 실행의 한 요청만 심사한다. 실행 권한과 사용 여부의 원본은 서버의 R이다."""

import asyncio
import hashlib
import json
import logging
from asyncio import sleep
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from inspect import iscoroutine
from typing import TYPE_CHECKING, Annotated
from uuid import UUID, uuid4, uuid5

from langchain_core.messages import ToolCall, ToolMessage
from langchain_core.tools import InjectedToolArg, tool

from app.contracts import Action, Approval, Scope, TimeWindow, ToolOutcome, ToolResult
from app.contracts.booking import ApprovedCall, CallEvidence
from app.contracts.interfaces import ActionConflict, DispatchGate, OperationStore, ToolSpec
from app.contracts.operations import ResourceReadError, same_action
from app.contracts.proactivity import StaleProblem
from app.core.logging import PhaseResult

from .check_approval import SavedCandidate
from .check_calendar import CalendarRead, invoke_calendar, verify_calendar
from .check_results import review_check, unreached
from .check_state import ApprovedStep, ClosedCheck, ExecutionState, ExecutionStep
from .check_store import CheckConflict, CheckCorrupt, TargetChange
from .checks import read_deadline, read_with_limit, valid_basis
from .completion import CompletionReview
from .executor import TRANSPORT_ERRORS
from .grants import Grant, authorize_request

if TYPE_CHECKING:
    from .check_requests import CheckInputs, CheckProviders
    from .runs import Run


logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ExecutionProviders:
    """승인된 작업의 결합 함수. 일정 변경이 가능한 제공자만 그 실행권 저장소를 연결한다."""

    store: OperationStore | None = None
    # 발신 없이 승인 원본만 연결하는 동기 함수. 명시적인 True만 허용한다.
    bind: Callable[..., bool]
    # 외부 요청 없이 확인할 수 있는 현재 전송 가능 상태. 결과 재조회는 계속 허용한다.
    ready: Callable[[Scope, UUID], bool] | None = None
    # Interaction이 접수 후 pending을 먼저 반환하기로 한 구성에서만 사용한다.
    recheck_pending_before_close: bool = False
    # 원래 통화가 끝나고 보고를 읽을 수 있을 때 돌아온다. 결과나 발신·쓰기 권한은 주지 않는다.
    # 지정하면 위 재조회를 모든 전화에 켜고, 최소 간격 이후 보고를 기다린다. 통화 중에 결과를
    # 알리지 않기 위해서다. 그동안 실행 자리는 비워 둔다.
    wait_report: Callable[[Action], Awaitable[None]] | None = None


@tool
async def update_booking_calendar(
    start: str, end: str, *, action: Annotated[Action, InjectedToolArg]
) -> ToolResult:
    """검증된 확정 구간 전체로 기존 일정 하나의 시작과 종료만 반영하도록 요청합니다."""
    raise ActionConflict("저장된 요청으로만 실행할 수 있습니다.")


@tool
async def propose_alternative(
    start: str, end: str, *, action: Annotated[Action, InjectedToolArg]
) -> ToolResult:
    """원래 예약을 유지한 상대가 제시한 다른 시간에 다시 전화해 확정할 승인을 요청합니다."""
    raise ActionConflict("새 승인으로만 실행할 수 있습니다.")


async def _guarded_recovery(action: Action) -> ToolResult:
    raise ActionConflict("저장된 실행 기록으로만 원래 작업을 조회할 수 있습니다.")


def execution_tools(execution: "CheckExecution") -> list[ToolSpec]:
    @tool(response_format="content_and_artifact")
    async def inspect_booking() -> tuple[str, ToolOutcome]:
        """기존 승인 대상과 시간대의 현재 조건을 다시 조회합니다. 발신이나 일정 쓰기는 없습니다."""
        return await execution.inspect()

    return [
        ToolSpec(tool=inspect_booking, display_name="기존 조건 재조회", needs_approval=False)
    ] + [
        ToolSpec(
            tool=tool,
            display_name=name,
            needs_approval=True,
            recover=_guarded_recovery,
            retry_on_unknown=False,
        )
        for tool, name in (
            (update_booking_calendar, "기존 일정 반영"),
            (propose_alternative, "다른 시간 제안"),
        )
    ]


def _digest(action: Action) -> str:
    raw = json.dumps(action.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def resolve_action_ref(step: ApprovedStep, inputs: "CheckInputs") -> Action:
    """복구에도 원래 참조만 허용한다. 연락처나 제공할 값은 실행 행에 복제하지 않는다."""
    requirements = step.grant.phone.requirements
    call = ApprovedCall(
        requirements=requirements,
        disclosures=inputs.limits.disclosures if requirements.disclosure_fields else (),
    )
    action = step.approval.action.model_copy(update={"arguments": call.model_dump(mode="json")})
    if not call.matches_choice(
        step.candidate.view, step.decision.decision, decided_at=step.decision.decided_at
    ) or (step.phone.action_digest and _digest(action) != step.phone.action_digest):
        raise ActionConflict("최초 발신 참조를 확인할 수 없습니다.")
    return action


def _calendar_ref(state: ExecutionState, phone_action: Action) -> Action:
    """저장한 변경 한 건이 원래 전화의 확정 구간과 같은지 대조한다. 재전송 권한은 없다."""
    step, phone = state.calendar, state.phone
    if not step or not phone.evidence or step.action_digest != _digest(step.action):
        raise ActionConflict("일정 수정 원본을 확인할 수 없습니다.")
    expected = authorize_request(
        state.grant,
        state.candidate,
        phone_action,
        phone.evidence,
        step.action.arguments.get("changes"),
        step.entered_at or phone.observed_at,
        operation_id=step.action.operation_id,
        entered_at=phone.entered_at,
        observed_at=phone.observed_at,
    )
    if not same_action(expected, step.action):
        raise ActionConflict("기존 일정 수정 요청과 다릅니다.")
    return expected


def _phone_phase(
    action: Action, phone: ExecutionStep, evidence: CallEvidence | None, observed: datetime
) -> str:
    if not evidence:
        return "unknown"
    if evidence.confirmed_window(action, entered_at=phone.entered_at, observed_at=observed):
        return "confirmed"
    if evidence.dispatch == "not_sent" or unreached(evidence):
        return "blocked"
    if evidence.effect == "unchanged" and evidence.target_match == "same":
        return "alternative" if evidence.answer == "alternatives" else "unchanged"
    return "unknown"


class _PendingReadSkipped(Exception):
    """선점 대기 중 추가 조회 조건만 사라졌다. 기존 pending 결과는 유효하다."""


async def _recover_phone(
    action: Action,
    grant: Grant,
    inputs: "CheckInputs",
    now: Callable[[], datetime],
    until: datetime,
) -> CallEvidence:
    """첫 응답 유실과 종료 뒤 조회 모두 원래 발신의 계정과 권한부터 확인한다."""
    read_by = read_deadline()
    call = ApprovedCall.model_validate(action.arguments)
    try:
        accounts = await read_with_limit(
            now, until, lambda: inputs.resources.list_accounts(grant.owner), read_by=read_by
        )
        if sum(a.account_id == grant.account_id for a in accounts) != 1:
            raise ResourceReadError("revoked")
        permissions = inputs.permissions() if call.disclosures else ()
        if not call.permits_disclosure(grant.owner, permissions, now()):
            raise ResourceReadError("revoked")
        result = await read_with_limit(
            now, until, lambda: inputs.phone.recover(action.model_copy(deep=True)), read_by=read_by
        )
        if call.disclosures and not call.permits_disclosure(
            grant.owner, inputs.permissions(), now()
        ):
            raise ResourceReadError("revoked")
    except (CheckConflict, CheckCorrupt, ActionConflict, ResourceReadError, StaleProblem):
        raise
    except Exception:
        # 제공자의 전송 예외는 원래 통화가 실패했다는 증거가 아니다.
        raise ResourceReadError("unavailable") from None
    if not isinstance(result, ToolResult):
        raise ResourceReadError("incomplete")
    return CallEvidence.from_result(action, result)


async def reconcile_once(
    closed: ClosedCheck,
    providers: "CheckProviders",
    inputs: "CheckInputs | None" = None,
) -> tuple[ExecutionState, str | None] | None:
    """닫힌 작업의 원래 보고만 읽는다. 발신·선점·쓰기를 허용하는 경로가 없다."""
    job, state = closed.recheck, closed.execution
    if not job or not job.attempt_id or not job.lease_until or providers.now() >= job.lease_until:
        raise TimeoutError
    inputs = inputs or providers.inputs(closed.scope, closed.proposal_id)
    phone = state.phone
    grant = state.grant
    action = resolve_action_ref(state, inputs)
    if job.kind == "phone":
        evidence = await _recover_phone(action, grant, inputs, providers.now, job.lease_until)
        if evidence.report != "final" and evidence.dispatch != "not_sent":
            return None
        if phone.dispatch == "sent" and evidence.dispatch == "not_sent":
            raise ActionConflict("기존 발신 사실과 다릅니다.")
        observed = providers.now()
        latest = phone.model_copy(
            update={
                "evidence": evidence,
                "observed_at": observed,
                "outcome": evidence.tool_outcome(),
                "dispatch": evidence.dispatch,
                "reads": job.attempts,
            }
        )
        return state.model_copy(update={"phone": latest}), _phone_phase(
            action, phone, evidence, observed
        )

    step = state.calendar
    expected = _calendar_ref(state, action)
    read = CalendarRead(
        grant=grant,
        inputs=inputs,
        entered_at=step.entered_at,
        now=providers.now,
        read_until=job.lease_until,
    )
    if providers.execution.store is None:
        raise ResourceReadError("revoked")
    result = await read.recover(expected, providers.execution.store)
    if result.outcome == ToolOutcome.UNKNOWN:
        return None
    if result.operation_id != expected.operation_id or (
        result.outcome == ToolOutcome.SUCCEEDED and result.data.get("target_matches") is not True
    ):
        raise ActionConflict("일정 원본을 확인할 수 없습니다.")
    latest = step.model_copy(
        update={
            "observed_at": read.observed_at,
            "outcome": result.outcome,
            "reads": job.attempts,
        }
    )
    return state.model_copy(update={"calendar": latest}), None


async def save_execution(
    run: "Run",
    update: Callable[[ExecutionState, datetime], ExecutionState],
    *,
    target: TargetChange | None = None,
    marker: bool = False,
) -> bool:
    """직접 받은 커밋 응답과 사후 조회를 구별한다. 불명확한 진입에는 전송권이 없다."""
    from .runs import RunRecord

    async with run._save_lock:
        if run._pending_execution_write:
            # 취소를 포함한 다음 전이는 이전 쓰기의 결과를 대조한 뒤에만 저장한다.
            raise ResourceReadError("unavailable")
        state = run.check
        original = await run.checks.ledger.body(run.id)
        if not original or "check" not in original:
            raise CheckConflict
        record = RunRecord.model_validate(original)
        if (run._cancellation or run.suspending) and original == run._pending_check_write:
            # 중단 직전 대기 쓰기가 확정됐지만 worker가 공개하기 전에 멈춘 경우다.
            record.validate_check()
            state = run.check = record.check
            run._stored_view_version = record.view_version
            run._pending_check_write = None
        if record.check != state or record.view_version != run._stored_view_version:
            raise CheckConflict
        record.validate_check()
        value = None

        def build(now):
            nonlocal value
            current = update(state.execution, now)
            record.check = state.model_copy(
                update={
                    "execution": current,
                    "version": state.version + 1,
                    "transition_id": uuid4(),
                }
            )
            record.validate_check()
            value = record.model_dump(mode="json")
            return value

        write = asyncio.create_task(
            run.checks.ledger.save_execution(
                run.id, state.version, build, target=target, preserve_ttl=marker
            )
        )
        direct = True
        try:
            await asyncio.shield(write)
        except (Exception, asyncio.CancelledError):
            direct = False
            await asyncio.gather(write, return_exceptions=True)
            if value is None:
                raise
            try:
                present = await run.checks.ledger.body(run.id)
            except (Exception, asyncio.CancelledError):
                if not marker:
                    run.defer_execution_write(original, value)
                raise
            if present != value:
                raise
        run.check = record.check
        run.changed.set()
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        return direct


async def suspend_execution(run: "Run") -> None:
    def allowed(state):
        return (
            run.suspending
            and not run._recovery_only
            and not run._cancellation
            and not run._ending
            and not run.expired
            and not state.cancelled
            and not state.finished
            and not state.suspended_version
        )

    if not allowed(run.check.execution):
        return

    def mark(state, _):
        # 실행 행 잠금을 기다리는 동안 취소 요청이 들어온 경우에도 표식을 발급하지 않는다.
        if not allowed(state):
            raise CheckConflict
        return state.model_copy(update={"suspended_version": run.check.version + 1})

    await save_execution(run, mark, marker=True)


async def restore_execution(run: "Run") -> None:
    """선점·공개 전에 한 번만 정상 중단을 소진한다. 미진입 발신은 항상 재확인한다."""
    state = run.check.execution
    run._recovery_only = True
    run._reconfirm_phone = bool(
        run.check.decision
        and not state.phone.entered_at
        and not state.blocked
        and not state.cancelled
        and not state.finished
    )
    if state.suspended_version:
        if state.suspended_version != run.check.version or state.cancelled or state.finished:
            raise CheckConflict
        try:
            consumed = await save_execution(
                run, lambda s, _: s.model_copy(update={"suspended_version": None}), marker=True
            )
        except (TimeoutError, ConnectionError, ResourceReadError):
            # DB에 어떤 버전이 남았는지 모르면 이 R만 격리한다.
            raise CheckConflict from None
        run._recovery_only = not consumed
    if state.phone.entered_at and not state.finished and not state.cancelled and not run.waiting:
        # 승인 당시의 원본 참조가 사라졌으면 새 입력으로 기존 그래프를 재개할 수 없다.
        try:
            inputs = await run.checks.providers.prepared(
                run.check.scope, run.check.proposal_id, restoring=True
            )
            action = resolve_action_ref(state, inputs)
        except (ResourceReadError, StaleProblem, TimeoutError, ConnectionError, ValueError):
            # 이미 진입한 작업만 종료 후 원본 대조 경로에서 확인한다.
            run._recovery_only = True
            run.check_reason = "unverified"
            return
        if state.calendar:
            _calendar_ref(state, action)


@dataclass(frozen=True, kw_only=True)
class _PhoneGate(DispatchGate):
    """발신 전 근거 기한은 통화 중의 중단 여부나 확정 마감과 별도로 적용한다."""

    evidence_until: datetime
    now: Callable[[], datetime]

    def allows(self, now: datetime) -> bool:
        # 제공자의 시각과 권한을 다시 읽은 직후의 서버 시각이 모두 유효해야 한다.
        return super().allows(now) and max(now, self.now()) < self.evidence_until


class CheckExecution:
    def __init__(self, run: "Run", *, inputs: "CheckInputs | None" = None):
        self.run = run
        self.providers = run.checks.providers.execution
        self.inputs = inputs or run.checks.providers.inputs(run.check.scope, run.check.proposal_id)
        self.decision = self.state.approval
        self.interrupt_id = self.state.interrupt_id
        self.call_id = self.state.phone.call_id
        self.candidate = self.state.candidate
        self.grant = self.state.grant
        self._direct_phone_result = False
        # 통화가 끝날 때까지 이 실행이 기다렸다가 원래 보고를 읽었는지
        self.waited_report = False
        # 통화가 끝나기를 기다리는 구성에서는 확정된 시각을 서버가 알고 있다. 일정도 서버가 옮긴다.
        self._moves_directly = bool(self.providers and self.providers.wait_report)
        # 이미 접수한 통화의 보고 대기·조회 중 재시작했다면 종료 후 조회로만 이어 간다.
        phone = self.state.phone
        self.report_only = bool(
            (self.grant.calendar or (self.providers and self.providers.wait_report))
            and not self.state.calendar
            and phone.dispatch == "sent"
            and phone.evidence
            and phone.evidence.report == "pending"
        )

    @property
    def state(self) -> ExecutionState:
        return self.run.check.execution

    def stopped(self) -> bool:
        run = self.run
        return bool(
            run.expired
            or run.suspending
            or run._cancellation
            or run._ending
            or run.trace.stop_requested.is_set()
            or self.state.cancelled
            or self.state.finished
            or self.state.blocked
            or run._recovery_only
            or self.state.grant != self.grant
            or not run.checks.providers.can_approve(run.check.scope, run.check.proposal_id)
        )

    def _can_repair(self, now: datetime) -> bool:
        promise = self.grant.calendar
        return bool(
            promise
            and now < promise.send_before
            and not self.report_only
            and not self.stopped()
            and not self.state.calendar
            and not self.state.repair_entered
        )

    def offered_followup(self) -> str | None:
        """이번 모델 호출에 보여 줄 명세만 고른다. 요청 시 원본과 실행권은 다시 검사한다."""
        phone = self.state.phone
        report = phone.evidence
        if (
            self.report_only
            or self.stopped()
            or self.state.calendar
            or not report
            or not phone.observed_at
        ):
            return None
        now = self.run.now()
        promise = self.grant.calendar
        if promise and now < promise.send_before:
            review = review_check(self.run.check, inputs=self.inputs)
            if "calendar" in review.missing:
                return update_booking_calendar.name
        req = self.grant.phone.requirements
        if (
            not self.run.check.supports_v2
            or now >= self.decision.expires_at
            or not req.duration_minutes
            or not report.alternatives
        ):
            return None
        action = resolve_action_ref(self.state, self.inputs)
        for start in report.alternatives:
            try:
                end = start.astimezone(UTC) + timedelta(minutes=req.duration_minutes)
                window = TimeWindow(start=start, end=end)
            except (OverflowError, ValueError):
                continue
            if report.supports_alternative(action, req.model_copy(update={"windows": (window,)})):
                return propose_alternative.name
        return None

    def confirmed_move(self, result: ToolMessage) -> dict | None:
        """방금 읽은 통화에서 승인한 변경이 확정됐으면 일정에 옮겨 적을 구간. 쓰기 권한은 주지 않는다."""
        phone = self.state.phone
        if (
            not self._moves_directly
            or result.tool_call_id != phone.call_id
            or self.offered_followup() != update_booking_calendar.name
        ):
            return None
        window = phone.evidence.confirmed_window(
            resolve_action_ref(self.state, self.inputs),
            entered_at=phone.entered_at,
            observed_at=phone.observed_at,
        )
        return window.model_dump(mode="json") if window else None

    @property
    def settled(self) -> bool:
        """모델에 더 물을 것 없이 저장한 근거로 완료를 검토할 수 있는지 확인한다."""
        calendar = self.state.calendar
        moved = self._moves_directly and calendar and calendar.observed_at
        return bool(self.report_only or moved)

    def _needs_no_model_decision(self, result: ToolMessage) -> bool:
        """문의의 최종 답변과 발신 접수를 구분해 추가 모델 판단이 필요한지 확인한다.

        기다렸다 읽은 보고는 옮길 일정도 새로 제안할 시간도 없으면 어떤 답이든 모델에 보내지 않는다.
        발신 전에 서버가 재시작해 다시 승인받은 실행의 답도 같다.
        """
        check = self.run.check
        if check is None:
            return False
        state = self.state
        phone = state.phone
        if (
            not self._direct_phone_result
            or ((self.run.restored or state.history) and not self.waited_report)
            or state.repair_entered
            or check.decision != state.decision
            or (self.grant.phone.requirements.mode != "inquire_only" and not self.waited_report)
            or self.grant.calendar
            or state.calendar
            or not phone.observed_at
            or phone.dispatch != "sent"
            or not phone.evidence
            or result.name != phone.action.tool_name
            or result.tool_call_id != phone.call_id
            or result.id != str(uuid5(phone.action.operation_id, "result"))
            or result.artifact != phone.outcome
        ):
            return False
        if phone.evidence.report == "pending":
            # 잘못된 보고도 검토에서는 미확인이다. 통화 사실이 없는 발신 접수만 허용한다.
            policy = phone.recheck
            if (
                phone.evidence.dispatch != "sent"
                or phone.outcome != ToolOutcome.UNKNOWN
                or phone.action.operation_id != self.grant.phone.operation_id
                or not phone.entered_at
                or (phone.reads and not self.waited_report)
                or not policy
                or phone.reads >= policy.max_attempts
                or self.run.now() >= policy.available_until
                or policy.min_interval_seconds
                >= (policy.available_until - phone.observed_at).total_seconds()
            ):
                return False
            try:
                ExecutionStep.model_validate(phone)
                CallEvidence.model_validate(phone.evidence)
            except ValueError:
                return False
        elif phone.evidence.report != "final" or (
            phone.outcome != ToolOutcome.SUCCEEDED and not self.waited_report
        ):
            return False

        review = review_check(check, inputs=self.inputs)
        if (
            review.excluded != ("calendar",)
            or review.waiting
            or review.repair
            or self.offered_followup() is not None
        ):
            return False
        if phone.evidence.report == "pending":
            return review.unknown == ("phone",)
        return self.waited_report or (review.met == ("phone",) and not review.unmet)

    async def review_completion(self, *, can_repair: bool) -> CompletionReview:
        return review_check(
            self.run.check,
            inputs=self.inputs,
            can_repair=can_repair and self._can_repair(self.run.now()),
        )

    async def enter_repair(self) -> bool:
        """최초 보완 진입의 저장 응답을 직접 받은 경우에만 모델에 한 번 더 묻는다."""

        def enter(state, now):
            if (
                not self._can_repair(now)
                or not review_check(self.run.check, inputs=self.inputs, can_repair=True).repair
            ):
                raise CheckConflict
            return state.model_copy(update={"repair_entered": True})

        try:
            direct = await save_execution(self.run, enter)
        except CheckConflict:
            return False
        return (
            direct
            and not self.stopped()
            and self.run.now() < self.grant.calendar.send_before
            and await self._current_entry()
        )

    async def inspect(self) -> tuple[str, ToolOutcome]:
        # 후속 질문 뒤에도 승인받은 참조만 읽는다. 조회 결과 자체는 변경·재발신 권한이 아니다.
        state = self.run.check.model_copy(update={"candidate": self.candidate})
        try:
            if not self.stopped():
                await self.run.checks.verify_candidate(self.run, state, inputs=self.inputs)
                return "원래 대상과 후보 시간의 조회 조건이 같습니다.", ToolOutcome.SUCCEEDED
        except (ResourceReadError, StaleProblem, ValueError):
            pass
        return "원래 대상과 후보 시간의 현재 조건을 확인할 수 없습니다.", ToolOutcome.UNKNOWN

    async def reconcile_cancelled(self) -> None:
        """취소됐거나 미취소 근거가 없는 복원에서는 이미 진입한 원본 한 건만 조회한다."""
        if not (self.state.cancelled or self.run._recovery_only):
            raise CheckConflict
        calendar = self.state.calendar
        if calendar and calendar.entered_at and not calendar.observed_at:
            # 실행권 저장소가 없으면 재선점하지 않고 종료 기록의 원본 재조회로 넘긴다.
            if self.providers is not None:
                await self._calendar(calendar.action.arguments["changes"])
        elif self.state.phone.entered_at and not self.state.phone.observed_at:
            await self._phone()

    async def _current_entry(self) -> bool:
        body = await self.run.checks.ledger.body(self.run.id)
        return bool(
            body
            and not self.stopped()
            and body.get("check") == self.run.check.model_dump(mode="json")
        )

    def _authorize(self, args: dict, op: UUID, now: datetime) -> Action:
        phone = self.state.phone
        if not phone.evidence or not phone.observed_at or not phone.entered_at:
            raise ValueError
        return authorize_request(
            self.grant,
            self.candidate,
            resolve_action_ref(self.state, self.inputs),
            phone.evidence,
            args,
            now,
            operation_id=op,
            entered_at=phone.entered_at,
            observed_at=phone.observed_at,
        )

    async def propose(self, call: ToolCall, turn: int) -> str | tuple[Approval, SavedCandidate]:
        prior = self.state.calendar
        if (
            self.stopped()
            # 모델이 명세에 없는 도구를 요청해도 실행하지 않는다. 이미 저장한 일정은 아래에서
            # 원래 요청과 완전히 같은지 확인하고 복원한다.
            or (not prior and call["name"] != self.offered_followup())
            or not call["id"]
            or call["id"] == self.call_id
            or any(call["id"] == prior.phone.call_id for prior in self.state.history)
            or set(call["args"]) != {"start", "end"}
            or not all(isinstance(v, str) and "T" in v for v in call["args"].values())
        ):
            raise ValueError
        if call["name"] == "propose_alternative" and not prior:
            window = TimeWindow.model_validate(call["args"])
            return await self._followup(window)
        if call["name"] != "update_booking_calendar":
            raise ValueError
        op = prior.action.operation_id if prior else uuid4()
        action = self._authorize(call["args"], op, self.run.now())
        step = ExecutionStep(
            action=action, turn=turn, call_id=call["id"], action_digest=_digest(action)
        )
        if prior:
            if prior.turn == turn and prior.call_id == step.call_id and prior.action != action:
                raise ActionConflict("저장한 후속 요청의 인자가 달라졌습니다.")
            if prior != step:
                raise ValueError
        else:

            def reserve(state, now):
                if state.calendar:
                    raise CheckConflict
                if self.stopped() or now >= self.grant.calendar.send_before:
                    return state.model_copy(update={"blocked": "calendar_unverified"})
                if action != self._authorize(call["args"], op, now):
                    raise CheckConflict
                return state.model_copy(update={"calendar": step})

            await save_execution(self.run, reserve)
            if self.state.blocked:
                raise ValueError("일정 수정 요청을 저장하지 않았습니다.")
        return str(op)

    async def _followup(self, window: TimeWindow | None = None) -> tuple[Approval, SavedCandidate]:
        if (
            not self.run.check.supports_v2
            or self.state.calendar
            or self.run.now() >= self.decision.expires_at
        ):
            raise ValueError
        approval, saved = self.candidate.followup(
            self.state.decision.decision.option_id, self.run.view_version + 1, window=window
        )
        self.state.check_followup(saved)
        if window is None:
            # 재확인에는 새 조건이 없다. 저장 전후 공통 검사에서 원본 조회 장애를 재시도한다.
            return approval, saved
        selection = self.run.check.selection.model_copy(update={"candidate_id": saved.operation_id})
        state = self.run.check.model_copy(update={"selection": selection, "candidate": saved})
        try:
            fresh = await self.run.checks.verify_candidate(self.run, state, inputs=self.inputs)
        except (StaleProblem, ResourceReadError, TimeoutError, ConnectionError):
            raise ValueError from None
        if not self.state.phone.evidence.supports_alternative(
            resolve_action_ref(self.state, self.inputs), fresh.calls[-1].requirements
        ):
            raise ValueError
        return approval, saved

    async def execute_one(
        self,
        call: ToolCall,
        approval: Approval | None,
        request_ref: str | None,
    ) -> ToolMessage | tuple[Approval, SavedCandidate]:
        if (approval is None) == (request_ref is None):
            raise ActionConflict("한 번에 한 요청만 실행할 수 있습니다.")
        step = self.state.phone if approval else self.state.calendar
        if not step or call["id"] != step.call_id or call["name"] != step.action.tool_name:
            raise ActionConflict("최초 도구 호출과 다릅니다.")
        if approval:
            original = next(
                (
                    s
                    for s in self.state.history
                    if s.candidate.operation_id == self.candidate.operation_id
                ),
                self.state,
            )
            view = original.candidate.view
            matches = (
                set(call["args"]) == {"start", "end"}
                and TimeWindow.model_validate(call["args"]) == view.approval.allowed_windows[0]
                if original.candidate.alternative
                else call["args"] == {"option": view.allowed_options[-1]}
            )
            if approval != self.decision or not matches:
                raise ActionConflict("승인한 발신 조건과 다릅니다.")
            if not step.entered_at and self.run._reconfirm_phone:
                return await self._followup()
        else:
            if (
                request_ref != str(step.action.operation_id)
                or step.action_digest != _digest(step.action)
                or set(call["args"]) != {"start", "end"}
                or TimeWindow.model_validate(call["args"])
                != TimeWindow.model_validate(step.action.arguments["changes"])
            ):
                raise ActionConflict("최초 일정 요청과 다릅니다.")

        async def respond():
            data = await self._phone() if approval else await self._calendar(call["args"])
            actual = self.state.phone if approval else self.state.calendar
            return ToolMessage(
                json.dumps(data, ensure_ascii=False),
                name=call["name"],
                tool_call_id=step.call_id,
                id=str(uuid5(step.action.operation_id, "result")),
                artifact=actual.outcome or ToolOutcome.FAILED,
            )

        if step.observed_at:
            return await respond()
        return await self.run.trace.invoke_tool(call["name"], respond(), call["args"])

    def _target(self, phase: str, until: datetime) -> TargetChange:
        previous = self._previous_phone()
        return TargetChange(
            key=self.run.check.selection.target_key or self.run.check.problem_key,
            operation_id=self.grant.phone.operation_id,
            until=until,
            phase=phase,
            previous_operation_id=previous.phone.action.operation_id if previous else None,
            history_complete=phase == "entered",
        )

    def _previous_phone(self) -> ApprovedStep | None:
        return next((s for s in reversed(self.state.history) if s.phone.entered_at), None)

    def _permitted(self, call: ApprovedCall) -> bool:
        permissions = self.inputs.permissions() if call.disclosures else ()
        return call.permits_disclosure(self.grant.owner, permissions, self.run.now())

    async def _bind(self, action: Action, *, read_by: float | None = None):
        fresh = await self.run.checks.verify_candidate(
            self.run, self.run.check, inputs=self.inputs, read_by=read_by
        )
        call = ApprovedCall.model_validate(action.arguments)
        if (
            self.stopped()
            or call not in fresh.calls
            or not self._permitted(call)
            or not valid_basis(fresh.context.basis, self.run.now())
        ):
            raise ValueError
        return fresh

    async def _enter_phone(self, action: Action) -> bool:
        # 원본 조회 중에는 발신 진입을 시도하지 않았다. 저장 응답 유실은 별도로 대조한다.
        try:
            fresh = await self._bind(action)
        except TRANSPORT_ERRORS:
            raise ResourceReadError("unavailable") from None
        basis = fresh.context.basis
        until = max(basis.reoffer_until, basis.reference_until, basis.proposal.expires_at)
        index = fresh.calls.index(ApprovedCall.model_validate(action.arguments))
        policy = fresh.rechecks[index]
        policy = policy.model_copy(
            update={"available_until": min(policy.available_until, basis.reference_until)}
        )

        def enter(state, now):
            if (
                self.stopped()
                or state.phone.entered_at
                or now >= fresh.expires_at
                or not valid_basis(basis, now)
            ):
                raise CheckConflict
            phone = state.phone.model_copy(
                update={"entered_at": now, "action_digest": _digest(action), "recheck": policy}
            )
            return state.model_copy(update={"phone": phone, "target_until": until})

        return await save_execution(self.run, enter, target=self._target("entered", until))

    async def _dispatch_gate(self, action: Action) -> DispatchGate | None:
        read_by = read_deadline()
        fresh = await self._bind(action, read_by=read_by)
        # 이미 승인한 선택에는 입력 마감 대신 방금 확인한 근거와 발신 마감을 적용한다.
        dial_before = self.grant.phone.requirements.dial_before
        deadline = min(fresh.expires_at, dial_before)
        if not await read_with_limit(self.run.now, deadline, self._current_entry, read_by=read_by):
            return None
        previous = self._previous_phone()
        view = self.candidate.view
        # 실제 수신처는 승인 표시용 사본·그래프와 분리하여 실행부에서만 대조한다.
        public = view.approval.model_copy(update={"destination": fresh.target.destination})
        call = ApprovedCall.model_validate(action.arguments)

        def stopped() -> bool:
            # 발신부의 마지막 비동기 조회 중에도 권한이 철회될 수 있다.
            try:
                return self.stopped() or not self._permitted(call)
            except Exception:
                return True

        gate = _PhoneGate(
            send_before=dial_before, stopped=stopped, evidence_until=deadline, now=self.run.now
        )
        if not gate.allows(self.run.now()):
            return None
        bound = self.providers.bind(
            action.model_copy(deep=True),
            view.model_copy(update={"approval": public}),
            self.state.decision.decision,
            decided_at=self.state.decision.decided_at,
            resource_id=fresh.context.basis.source.resource_id,
            target=fresh.target,
            previous_report=previous.phone.evidence if previous else None,
        )
        if iscoroutine(bound):
            # 잘못 연결된 비동기 함수의 본문은 실행하지 않는다.
            bound.close()
        return gate if bound is True and gate.allows(self.run.now()) else None

    async def _dispatch(self, action: Action) -> CallEvidence | None:
        # 진입을 직접 저장한 프로세스만 invoke 전 실패를 미발신으로 판정할 수 있다.
        try:
            gate = await self._dispatch_gate(action)
        except Exception:
            gate = None
            reason = "stopped"
        else:
            reason = "denied"
        if gate is None:
            return CallEvidence(
                dispatch="not_sent",
                reason=reason,
                report="unavailable",
                target_match="unknown",
                effect="unknown",
                answer="unknown",
                alternatives=(),
            )
        # invoke에 진입했다면 응답 유실만으로 미발신을 확정하지 않는다.
        try:
            result = await self.inputs.phone.invoke(action.model_copy(deep=True), gate=gate)
            if not isinstance(result, ToolResult):
                return None
            return CallEvidence.from_result(action, result)
        except (CheckConflict, CheckCorrupt, ActionConflict):
            raise
        except Exception:
            # SDK별 전송 오류와 잘못된 응답은 원래 발신만 조회한다. 취소는 전파한다.
            return None

    async def _phone(self) -> dict:
        action = resolve_action_ref(self.state, self.inputs)
        phone = self.state.phone
        if not phone.entered_at and self.state.blocked:
            return {"dispatch": "not_sent", "reason": "denied"}
        if not phone.observed_at:
            try:
                direct = not phone.entered_at and await self._enter_phone(action)
            except (StaleProblem, ResourceReadError, ValueError, CheckConflict):
                if self.state.phone.entered_at:
                    raise
                await self._block("phone_unverified")
                return {"dispatch": "not_sent", "reason": "denied"}
            evidence = await self._dispatch(action) if direct else None
            recovered = evidence is None
            policy = self.state.phone.recheck
            if recovered and policy and phone.reads < policy.max_attempts:
                try:
                    evidence = await _recover_phone(
                        action, self.grant, self.inputs, self.run.now, policy.available_until
                    )
                except (CheckCorrupt, ActionConflict):
                    raise
                except (ValueError, ResourceReadError, StaleProblem):
                    pass
            await self._record_phone(action, evidence, recovered=recovered)
            if (
                direct
                and not recovered
                and evidence.dispatch == "sent"
                and evidence.report == "pending"
                and (
                    self.providers.wait_report is not None
                    # 통화의 끝을 모르는 발신부에서는 일정을 옮길 때만 한 번 더 읽는다.
                    or (self.grant.calendar and self.providers.recheck_pending_before_close is True)
                )
                and not self.stopped()
            ):
                await self._recheck_pending(action)
                promise = self.grant.calendar
                self.report_only = not self.run.active or bool(
                    promise and self.run.now() >= promise.send_before
                )
        phone = self.state.phone
        evidence = phone.evidence
        facts = evidence.for_model() if evidence else {"effect": "unknown"}
        window = evidence and evidence.confirmed_window(
            action, entered_at=phone.entered_at, observed_at=phone.observed_at
        )
        facts["verified_window"] = window.model_dump(mode="json") if window else None
        facts["calendar_pending"] = bool(window and self.grant.calendar and not self.report_only)
        facts["needs_review"] = bool(
            not evidence
            or (
                not window
                and (
                    evidence.target_match == "different"
                    or evidence.effect in ("booked", "rescheduled")
                )
            )
        )
        facts["followup_blocked"] = self.report_only or self.stopped()
        return facts

    async def _recheck_pending(self, action: Action) -> None:
        """통화 중에 결과를 알리지 않도록 닫기 전에 원래 발신을 한 번 조회한다.

        일정 반영을 위한 재개와 결과 조회에는 각각의 마감을 적용한다.
        """
        run = self.run
        phone = self.state.phone
        policy = phone.recheck
        if not policy or phone.reads >= policy.max_attempts:
            return
        until = policy.available_until
        if policy.min_interval_seconds >= (until - phone.observed_at).total_seconds():
            return
        due = phone.observed_at + timedelta(seconds=policy.min_interval_seconds)
        try:
            expires_at = await read_with_limit(
                run.now, until, lambda: run.checks.ledger.expires_at(run.id)
            )
        except (ResourceReadError, *TRANSPORT_ERRORS):
            return
        until = min(until, expires_at)
        if due >= until or run.now() >= until or self.stopped():
            return
        promise = self.grant.calendar
        resume_until = min(until, promise.send_before) if promise else until
        remaining = (due - run.now()).total_seconds()
        if remaining > 0 and due >= resume_until:
            # 최소 간격이 끝날 때 이미 쓰기가 불가능하면 종료 후 조회가 이어받는다.
            return
        if remaining > 0 or self.providers.wait_report:
            if run._slot is None:
                return
            run._release(run._slot)
            timeout = None
            result = PhaseResult()
            try:
                # 최소 조회 간격부터 보고 수신까지 한 구간으로 잰다. 재개 자리는 그 뒤에 얻는다.
                with run.trace.log.phase("phone_result_wait", result=result):
                    if remaining > 0:
                        await sleep(remaining)
                    if self.stopped():
                        result.status = "cancelled"
                        return
                    if run.now() >= until:
                        result.status, result.error_code = "failed", "TIMEOUT"
                        return
                    seconds = (resume_until - run.now()).total_seconds()
                    if seconds <= 0:
                        result.status, result.error_code = "failed", "TIMEOUT"
                    elif self.providers.wait_report is not None:
                        timeout = asyncio.timeout(seconds)
                        async with timeout:
                            await self.providers.wait_report(action.model_copy(deep=True))
            except Exception as exc:
                if timeout is None:
                    raise
                # 보고 대기 오류도 계측한 뒤, 원래처럼 기한이 남으면 조회로 결과를 확인한다.
                logger.warning("통화 보고 대기 중단 (%s)", type(exc).__name__)
            ready = seconds > 0 and (timeout is None or not timeout.expired())
            if ready and not self.stopped():
                await run.resume_after_report(resume_until)
        if not due <= run.now() < until or self.stopped():
            return
        if run.active:
            await self._read_pending(action, phone, due, until)
        else:
            with run.checks.rechecks.pending_read() as allowed:
                if allowed:
                    await self._read_pending(action, phone, due, until)

    async def _read_pending(
        self, action: Action, phone: ExecutionStep, due: datetime, until: datetime
    ) -> None:
        run = self.run

        # 대기 중 취소·종료된 실행에는 진입하지 않는다. 조회 전에 횟수를 저장하므로
        # 조회 도중 중단되더라도 같은 시도를 다시 예약하지 않는다.
        def claim(state, now):
            if state.phone != phone:
                raise CheckConflict
            if self.stopped() or not due <= now < until:
                raise _PendingReadSkipped
            claimed = phone.model_copy(update={"reads": phone.reads + 1, "observed_at": now})
            return state.model_copy(update={"phone": claimed})

        target = self._target("unknown", self.state.target_until)
        try:
            claimed_here = await save_execution(run, claim, target=target)
        except _PendingReadSkipped:
            return
        if not claimed_here or self.stopped() or run.now() >= until:
            return
        self.waited_report = self.providers.wait_report is not None
        claimed = self.state.phone
        try:
            report = await _recover_phone(action, self.grant, self.inputs, run.now, until)
        except (CheckCorrupt, ActionConflict):
            raise
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return
        except ResourceReadError as exc:
            if exc.code in ("revoked", "not_found"):
                await self._block("phone_unverified")
            return
        except (StaleProblem, ValueError):
            return
        if report.dispatch == "not_sent":
            raise ActionConflict("기존 발신 사실과 다릅니다.")
        if report.report != "final" or self.stopped() or run.now() >= until:
            return
        try:
            await self._record_phone(
                action, report, recovered=True, pending=claimed, read_until=until
            )
        except _PendingReadSkipped:
            return

    async def _record_phone(
        self,
        action: Action,
        evidence: CallEvidence | None,
        *,
        recovered: bool,
        pending: ExecutionStep | None = None,
        read_until: datetime | None = None,
    ) -> None:
        observed = self.run.now()
        phase = _phone_phase(action, self.state.phone, evidence, observed)
        # 응답을 잃어 곧바로 대조했을 때는 통화가 아직 진행 중일 수 있다. 최종 보고가 없으면
        # 읽은 횟수로 세지 않아, 통화가 끝나기를 기다렸다 읽은 실행과 구분한다.
        first_read = recovered and evidence is not None and evidence.report == "final"

        def record(state, now):
            if state.phone.action_digest != _digest(action):
                raise CheckConflict
            if pending is None and state.phone.observed_at:
                raise CheckConflict
            if pending is not None and (
                state.phone != pending
                or not pending.evidence
                or pending.evidence.report != "pending"
                or pending.dispatch != "sent"
                or not evidence
                or evidence.report != "final"
            ):
                raise CheckConflict
            if pending is not None:
                if self.stopped() or read_until is None or now >= read_until:
                    raise _PendingReadSkipped
                try:
                    permitted = self._permitted(ApprovedCall.model_validate(action.arguments))
                except Exception:
                    permitted = False
                if not permitted:
                    raise _PendingReadSkipped
                if not self.run.active:
                    # 자리 대기 제한으로 일찍 끝나도 재시작 뒤 새 쓰기를 허용하지 않는다.
                    state = state.model_copy(update={"blocked": "calendar_unverified"})
            return state.model_copy(
                update={
                    "phone": state.phone.model_copy(
                        update={
                            "observed_at": observed,
                            "evidence": evidence,
                            "dispatch": evidence.dispatch if evidence else "unknown",
                            "reads": pending.reads if pending else int(first_read),
                            "outcome": evidence.tool_outcome() if evidence else ToolOutcome.UNKNOWN,
                        }
                    )
                }
            )

        saved = await save_execution(
            self.run, record, target=self._target(phase, self.state.target_until)
        )
        self._direct_phone_result = saved and (not recovered or self.waited_report)

    async def _block(self, reason: str) -> None:
        await save_execution(
            self.run, lambda state, _: state.model_copy(update={"blocked": reason})
        )

    async def finish(self) -> None:
        def finish(state, now):
            reason = state.blocked
            if self.run._recovery_only and not (state.calendar and state.calendar.entered_at):
                reason = reason or "unclean_restart"
            return state.model_copy(update={"finished": True, "blocked": reason})

        await save_execution(self.run, finish)

    async def _calendar(self, args: dict) -> dict:
        if self.providers.store is None:
            raise ResourceReadError("revoked")
        step = self.state.calendar
        action = _calendar_ref(self.state, resolve_action_ref(self.state, self.inputs))
        if not step.observed_at:
            direct = False
            send_before = self.grant.calendar.send_before
            if not step.entered_at:
                if self.stopped():
                    return {"calendar": "not_sent", "reason": "stopped"}
                try:
                    policy, send_before = await read_with_limit(
                        self.run.now,
                        send_before,
                        lambda: verify_calendar(
                            action, self.grant, self.candidate, self.inputs, self.run.now
                        ),
                    )
                except (StaleProblem, ResourceReadError, ValueError, *TRANSPORT_ERRORS):
                    await self._block("calendar_unverified")
                    return {"calendar": "not_sent", "reason": "unverified"}

                def enter(state, now):
                    if state.calendar != step:
                        raise CheckConflict
                    if self.stopped() or now >= send_before:
                        # 잠금을 기다리다 중단되면 진입 없이 미반영 사실만 남긴다.
                        return state.model_copy(update={"blocked": "calendar_unverified"})
                    if self._authorize(args, action.operation_id, now) != action:
                        raise CheckConflict
                    return state.model_copy(
                        update={
                            "calendar": step.model_copy(
                                update={"entered_at": now, "recheck": policy}
                            )
                        }
                    )

                direct = await save_execution(self.run, enter)
                if self.state.blocked:
                    return {"calendar": "not_sent", "reason": "unverified"}
            gate = DispatchGate(send_before=send_before, stopped=self.stopped)
            current = self.state.calendar
            read = CalendarRead(
                grant=self.grant,
                inputs=self.inputs,
                entered_at=current.entered_at,
                now=self.run.now,
                read_until=(
                    current.recheck.available_until
                    if current.recheck and current.reads < current.recheck.max_attempts
                    else current.entered_at
                ),
            )
            dispatch = []
            result = await invoke_calendar(
                action,
                self.candidate,
                self.providers.store,
                gate,
                read=read,
                recover=not direct,
                authorized=self._current_entry,
                record_dispatch=dispatch.append,
            )
            if result.operation_id != action.operation_id or (
                result.outcome == ToolOutcome.SUCCEEDED
                and result.data.get("target_matches") is not True
            ):
                raise ActionConflict("같은 일정의 검증 결과를 확인할 수 없습니다.")

            observed = (
                read.observed_at if result.outcome == ToolOutcome.SUCCEEDED else self.run.now()
            )

            def record(state, now):
                if state.calendar.action != action or state.calendar.observed_at:
                    raise CheckConflict
                return state.model_copy(
                    update={
                        "calendar": state.calendar.model_copy(
                            update={
                                "observed_at": observed,
                                "outcome": result.outcome,
                                "dispatch": dispatch[0] if dispatch else "unknown",
                                "reads": int(read.attempted),
                            }
                        )
                    }
                )

            await save_execution(self.run, record)
        return {"calendar": self.state.calendar.outcome.value}
