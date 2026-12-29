"""확인 실행의 복원 정보. 제공자 객체와 원본 알림은 저장하지 않는다."""

import hashlib
import json
from datetime import datetime
from typing import Literal, get_args
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.contracts import (
    Action,
    Approval,
    ApprovalStatus,
    BookingApprovalView,
    BookingDecision,
    BookingResult,
    PushNotification,
    ResultPreview,
    Scope,
    Task,
    TaskResult,
    TaskStatus,
    ToolOutcome,
)
from app.contracts.booking import CallEvidence, TargetRefs
from app.contracts.operations import DispatchState, RecheckPolicy
from app.contracts.proactivity import StaleProblem
from app.core.run_access import RunAccess

from .check_approval import Digest, SavedCandidate
from .check_selection import CheckSelection
from .grants import Grant, select_option
from .state import CheckIssue, Mode, ReviewState


class RevokedProblem(StaleProblem):
    """기존 승인 후보의 원본을 조회할 권한이 명시적으로 회수됐다."""


ACCESS_GUIDANCE = "접근 권한이 해제됐어요. 앱에서 계정 연결과 권한을 다시 확인해 주세요."


def check_task(scope: Scope, task_id: UUID) -> Task:
    return Task(
        task_id=task_id,
        scope=scope,
        source="proactive",
        goal="제안의 처리 가능 여부만 확인하세요. 필요하면 대상을 질문하세요.",
        constraints=["허용된 조회로만 확인하고, 승인이나 실행이 끝났다고 말하지 마세요."],
    )


def identify_target(scope: Scope, refs: TargetRefs) -> str:
    """제공자가 같은 예약으로 확인한 참조만 합친다. 계정과 일정 수정 버전은 식별자가 아니다."""
    if not refs.target_ref:
        raise ValueError("같은 예약인지 확인할 수 없습니다.")
    key = (str(scope.user_id), str(scope.assistant_id), refs.branch_ref, refs.target_ref)
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


class DecisionRecord(BaseModel, frozen=True, extra="forbid"):
    run_id: UUID
    candidate_version: Literal[1]
    decision: BookingDecision
    status: Literal[ApprovalStatus.APPROVED, ApprovalStatus.REJECTED]
    decided_at: AwareDatetime
    transition_id: UUID

    @model_validator(mode="after")
    def check_status(self):
        if self.decision.approve != (self.status == ApprovalStatus.APPROVED):
            raise ValueError("저장한 결정과 승인 상태가 다릅니다.")
        return self


class DiscardRecord(BaseModel, frozen=True, extra="forbid"):
    approval_id: UUID
    candidate_version: Literal[1]
    interrupt_id: str = Field(min_length=1)
    call_id: str = Field(min_length=1)
    reason: Literal["changed", "resolved", "stale", "access_revoked", "followup_revoked"]
    transition_id: UUID
    responded: StrictBool = False


class ExecutionStep(BaseModel, frozen=True, extra="forbid"):
    """P는 공개 후보 참조와 원본 해시만, C는 서버가 고정한 최초 변경만 저장한다."""

    action: Action
    call_id: str = Field(min_length=1)
    turn: int | None = Field(default=None, ge=0, strict=True)
    action_digest: Digest | None = None
    entered_at: AwareDatetime | None = None
    observed_at: AwareDatetime | None = None
    outcome: ToolOutcome | None = None
    evidence: CallEvidence | None = None
    dispatch: DispatchState | None = Field(default=None, exclude_if=lambda v: v is None)
    recheck: RecheckPolicy | None = Field(default=None, exclude_if=lambda v: v is None)
    reads: int = Field(default=0, ge=0, strict=True, exclude_if=lambda v: v == 0)

    @model_validator(mode="after")
    def check_step(self):
        if (
            (self.outcome is None) != (self.observed_at is None)
            or (self.entered_at and not self.action_digest)
            or (self.observed_at and (not self.entered_at or self.observed_at < self.entered_at))
            or (
                self.evidence
                and (
                    self.evidence.operation_id not in (None, self.action.operation_id)
                    or self.outcome != self.evidence.tool_outcome()
                )
            )
        ):
            raise ValueError("진입 기록과 결과의 작업이 다릅니다.")
        return self


class ApprovedStep(BaseModel, frozen=True, extra="forbid"):
    approval: Approval
    interrupt_id: str = Field(min_length=1)
    candidate: SavedCandidate
    decision: DecisionRecord
    grant: Grant
    phone: ExecutionStep
    target_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_step(self):
        op = self.candidate.operation_id
        if (
            self.approval.status != ApprovalStatus.APPROVED
            or self.approval.approval_id != self.grant.approval_id
            or self.approval.expires_at != self.candidate.view.approval.expires_at
            or self.decision.run_id != self.grant.run_id
            or self.grant
            != select_option(self.candidate, self.decision.decision, self.decision.decided_at)
            or self.phone.action != self.approval.action
            or self.phone.action.operation_id != op
            or self.phone.action.scope != self.grant.owner
            or self.phone.action.task_id != self.grant.task_id
            or self.phone.action.arguments != {"candidate_id": str(op)}
            or self.phone.action.tool_name != self.candidate.phone_tool
            or self.phone.action.expected_revision is not None
            or bool(self.phone.entered_at) != bool(self.target_until)
            or (
                self.phone.entered_at
                and self.phone.entered_at >= self.grant.phone.requirements.dial_before
            )
        ):
            raise ValueError("저장된 발신과 승인 범위가 다릅니다.")
        return self

    def check_followup(self, candidate: SavedCandidate) -> None:
        view = candidate.view
        window = view.approval.allowed_windows[0] if view.reason == "alternative" else None
        if window:
            e = self.phone.evidence
            req = self.grant.phone.requirements
            if (
                not e
                or e.target_match != "same"
                or e.effect != "unchanged"
                or e.answer != "alternatives"
                or req.purpose != "reschedule"
                or window.start not in e.alternatives
                or any(w.start <= window.start and window.end <= w.end for w in req.windows)
                or not req.model_copy(update={"windows": (window,)}).allows_window(window)
            ):
                raise ValueError("기존 예약 유지와 다른 시간의 근거가 없습니다.")
        elif self.phone.entered_at:
            raise ValueError("진입한 작업을 재확인할 수 없습니다.")
        _, expected = self.candidate.followup(
            self.decision.decision.option_id,
            view.view_version,
            window=window,
            approval_id=view.approval.approval_id,
            operation_id=candidate.operation_id,
        )
        if candidate != expected or view.view_version <= self.candidate.view.view_version:
            raise ValueError("이전 승인과 새 승인 범위가 다릅니다.")


class ExecutionState(ApprovedStep):
    history: tuple[ApprovedStep, ...] = ()
    calendar: ExecutionStep | None = None
    cancelled: StrictBool = False
    finished: StrictBool = False
    repair_entered: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    blocked: Literal["phone_unverified", "calendar_unverified", "unclean_restart"] | None = None
    suspended_version: int | None = Field(default=None, strict=True, gt=0)

    def validate_for(self, state: "CheckState") -> None:
        if (
            self.grant.run_id != state.run_id
            or self.grant.owner != state.scope
            or self.grant.task_id != state.task_id
            or self.candidate.proposal_id != state.proposal_id
            or self.grant.basis_digest != state.basis_digest
            or self.suspended_version not in (None, state.version)
        ):
            raise ValueError("실행 작업의 소유 범위가 다릅니다.")
        previous = None
        approvals, operations = set(), set()
        for step in (*self.history, self):
            if step.approval.approval_id in approvals or (
                step.candidate.view.reason != "reconfirm"
                and step.candidate.operation_id in operations
            ):
                raise ValueError("이미 처리된 승인 또는 작업입니다.")
            approvals.add(step.approval.approval_id)
            operations.add(step.candidate.operation_id)
            if previous:
                previous.check_followup(step.candidate)
            elif step.candidate.view.reason not in (
                "initial",
                "changed",
            ) or step.candidate.previous_approval_id != (
                state.discards[-1].approval_id if state.discards else None
            ):
                raise ValueError("최초 승인 근거가 다릅니다.")
            previous = step
        if state.decision:
            if (
                self.decision != state.decision
                or self.grant != state.grant
                or self.candidate != state.candidate
                or self.phone.call_id != state.call_id
                or self.interrupt_id != state.interrupt_id
            ):
                raise ValueError("원래 승인 중단이 다릅니다.")
        elif state.candidate:
            if (
                state.candidate.view.approval.approval_id in approvals
                or self.calendar
                or self.blocked
                or self.finished
            ):
                raise ValueError("새 승인으로 이어갈 수 없는 실행입니다.")
            self.check_followup(state.candidate)
        if self.calendar and (
            not self.grant.calendar
            or not self.phone.evidence
            or self.calendar.turn is None
            or self.calendar.evidence is not None
            or self.calendar.action.tool_name != "update_booking_calendar"
            or self.calendar.call_id == self.phone.call_id
        ):
            raise ValueError("후속 변경의 근거가 없습니다.")


class CheckRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    access: RunAccess | None = Field(default=None, exclude_if=lambda value: value is None)
    run_id: UUID
    task_id: UUID
    scope: Scope
    request_id: UUID
    proposal_id: UUID
    # 종료 후에는 결과 화면의 모드만 남긴다. 이전 형식은 모두 모의 실행이다.
    model_mode: Mode = Field(default="mock", exclude_if=lambda v: v == "mock")
    problem_key: str = Field(pattern="^[0-9a-f]{64}$")
    version: int = Field(default=1, strict=True, gt=0)
    transition_id: UUID = Field(default_factory=uuid4)
    decision: DecisionRecord | None = Field(default=None, exclude_if=lambda v: v is None)
    execution: ExecutionState | None = Field(default=None, exclude_if=lambda v: v is None)
    discards: tuple[DiscardRecord, ...] = Field(default=(), exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def check_history(self):
        ids = [item.approval_id for item in self.discards]
        if len(ids) != len(set(ids)) or (
            self.decision
            and (self.decision.run_id != self.run_id or self.decision.decision.approval_id in ids)
        ):
            raise ValueError("한 승인안에는 결정 또는 폐기 하나만 저장할 수 있습니다.")
        return self


def needs_detailed_terms(
    *,
    options: int,
    duration: int | None,
    expires: datetime,
    dial: datetime,
    confirm: datetime | None,
    calendar: datetime | None,
) -> bool:
    # 두 선택과 단일 시한으로 표현할 수 있는 최초 요청만 구버전에서 보여 준다.
    return (
        options != 2
        or duration is not None
        or dial != expires
        or confirm != dial
        or calendar not in (None, dial)
    )


def requires_v2(view: BookingApprovalView) -> bool:
    return view.reason != "initial" or needs_detailed_terms(
        options=len(view.allowed_options),
        duration=view.duration_minutes,
        expires=view.approval.expires_at,
        dial=view.dial_before,
        confirm=view.confirm_before,
        calendar=view.calendar_before,
    )


class ApprovalNotice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    scope: Scope
    push: PushNotification
    status: Literal["pending"] = "pending"

    @classmethod
    def for_approval(cls, scope: Scope, approval: Approval) -> "ApprovalNotice":
        return cls(
            scope=scope,
            push=PushNotification(
                kind="approval", reference_id=approval.approval_id, expires_at=approval.expires_at
            ),
        )


class CheckState(CheckRef):
    basis_digest: str = Field(pattern="^[0-9a-f]{64}$")
    # 등록부가 아직 비어 있어도 접수 때의 확인 기한을 넘겨 기다리지 않는다.
    check_until: AwareDatetime | None = Field(default=None, exclude_if=lambda v: v is None)
    # 새 접수에서만 미전송을 보증한다. 이전 형식의 v1은 전송 직후 멈췄을 수도 있다.
    hold_ready: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    # 보류 요청을 보내기 전에 저장한다. 재기동 시에는 같은 제안의 보류 여부만 읽는다.
    hold_pending: StrictBool = Field(default=False, exclude_if=lambda v: not v)
    model_digest: Digest | None = Field(default=None, exclude_if=lambda v: v is None)
    selection: CheckSelection = Field(default_factory=CheckSelection)
    supports_v2: StrictBool = False
    interrupt_id: str | None = Field(default=None, min_length=1)
    call_id: str | None = Field(default=None, min_length=1)
    candidate: SavedCandidate | None = None
    approval_notice: ApprovalNotice | None = None
    grant: Grant | None = Field(default=None, exclude_if=lambda v: v is None)

    @property
    def pending_discard(self) -> DiscardRecord | None:
        if self.discards and not self.discards[-1].responded:
            return self.discards[-1]
        return None

    def mark_responded(self) -> None:
        if old := self.pending_discard:
            self.discards = (*self.discards[:-1], old.model_copy(update={"responded": True}))


CheckReason = Literal[
    "stale",
    "followup_revoked",
    "display",
    "expired",
    "unverified",
    "rejected",
    "resolved",
    "unsupported",
    "error",
    CheckIssue,
]


def check_review_reason(review: ReviewState, *, failed: bool) -> CheckReason:
    """정상 종료와 종료 직전 복원에서 같은 승인 전 판정을 사용한다."""
    if "check_issue" not in review:
        # 기존 그래프는 문의·확정이 모두 미지원으로 확인됐을 때만 unmet이 비어 있다.
        return "unverified" if review["unmet"] or failed else "unsupported"
    issue = review["check_issue"]
    expected = [] if issue == "call_unsupported" else ["check"]
    if issue not in get_args(CheckIssue) or review["unmet"] != expected:
        raise ValueError("확인한 사유와 종료 근거가 다릅니다.")
    return "unverified" if failed and issue == "call_unsupported" else issue


class ResultRecheck(BaseModel, frozen=True, extra="forbid"):
    """하나의 원래 작업만 조회한다. 조회 선점은 변경 실행권과 별개다."""

    kind: Literal["phone", "calendar"]
    operation_id: UUID
    next_at: AwareDatetime
    until: AwareDatetime
    attempts: int = Field(ge=0, strict=True)
    attempt_id: UUID | None = None
    lease_until: AwareDatetime | None = None
    stopped: Literal["verified", "expired", "exhausted", "revoked", "conflict"] | None = None

    @model_validator(mode="after")
    def check_claim(self):
        if bool(self.attempt_id) != bool(self.lease_until) or (self.stopped and self.attempt_id):
            raise ValueError("결과 조회 선점 기록이 다릅니다.")
        return self


class ClosedCheck(CheckRef):
    # 최초 결과와 같은 종료인지 확인할 수 있어야 재조회나 정리 이후에도 저장 응답을 대조한다.
    format_version: Literal[1, 2] = 1
    closure_id: UUID | None = None
    first_result_digest: Digest | None = None
    result_version: int = Field(default=1, strict=True, gt=0)
    result: TaskResult | None = None
    booking_result: BookingResult | None = None
    result_preview: ResultPreview | None = None
    missing: tuple[str, ...] = ()
    result_notice: PushNotification | None = None
    resolve: StrictBool = False
    expires_at: AwareDatetime | None = None
    recheck: ResultRecheck | None = None
    cleanup_pending: StrictBool = True
    reason: CheckReason | None = None
    status: Literal[
        TaskStatus.COMPLETED, TaskStatus.PARTIAL_FAILED, TaskStatus.CANCELLED, TaskStatus.FAILED
    ]
    view_version: int = Field(default=1, strict=True, gt=0)

    @model_validator(mode="after")
    def check_closed_decision(self):
        if self.reason in get_args(CheckIssue) and (self.decision or self.execution):
            raise ValueError("승인 전 조회 사유로 결정이나 실행 결과를 대체할 수 없습니다.")
        if self.reason == "followup_revoked" and not self.execution:
            raise ValueError("재확인이나 대안 승인에는 이전 실행 근거가 필요합니다.")
        if self.format_version == 2:
            from .check_results import project_result

            if (
                not self.closure_id
                or not self.first_result_digest
                or not self.expires_at
                or not self.result_notice
                or self.result_notice.kind != "result"
                or self.result_notice.reference_id != self.run_id
                or self.result_notice.expires_at != self.expires_at
                or (
                    self.execution
                    and (
                        self.execution.grant.owner != self.scope
                        or self.execution.grant.run_id != self.run_id
                        or self.execution.grant.task_id != self.task_id
                        or self.execution.candidate.proposal_id != self.proposal_id
                        or (
                            self.decision
                            and self.decision.decision.approve
                            and self.decision != self.execution.decision
                        )
                    )
                )
            ):
                raise ValueError("종료 결과와 실행 참조가 다릅니다.")
            # 조회로 근거가 갱신된 뒤에도 현재 버전의 모든 공개 값을 대조한다.
            # 최초 비교값은 종료 저장 응답 유실을 대조하기 위해 갱신하지 않는다.
            expected = project_result(self, self.status, self.reason)
            if (
                self.status != expected.result.status
                or self.result != expected.result
                or self.booking_result != expected.booking
                or self.result_preview != expected.preview
                or self.missing != expected.missing
                or self.resolve != expected.resolve
                or (self.result_version == 1 and self.first_result_digest != expected.digest())
            ):
                raise ValueError("저장된 결과와 현재 실행 근거가 다릅니다.")
            if self.recheck:
                step = getattr(self.execution, self.recheck.kind, None)
                if (
                    not step
                    or not step.entered_at
                    or not step.recheck
                    or self.recheck.operation_id != step.action.operation_id
                    or self.recheck.until > min(self.expires_at, step.recheck.available_until)
                    or self.recheck.next_at > self.recheck.until
                    or self.recheck.attempts > step.recheck.max_attempts
                    or self.recheck.attempts < step.reads
                    or (self.recheck.lease_until and self.recheck.lease_until > self.recheck.until)
                    or (
                        not self.recheck.stopped
                        and (
                            step.dispatch == "not_sent"
                            or step.outcome not in (None, ToolOutcome.UNKNOWN)
                            or (step.evidence and step.evidence.report == "final")
                            or (
                                self.recheck.kind == "phone"
                                and self.execution.calendar
                                and self.execution.calendar.entered_at
                            )
                        )
                    )
                ):
                    raise ValueError("결과 조회 대상 또는 기한이 다릅니다.")
        elif (
            self.result
            or self.result_preview
            or self.result_notice
            or self.recheck
            or self.resolve
            or self.booking_result
            or self.missing
            or self.first_result_digest
            or self.result_version != 1
        ):
            raise ValueError("이전 종료 기록에는 새 인계 정보를 넣을 수 없습니다.")
        rejected = self.decision is not None and not self.decision.decision.approve
        if (self.reason == "rejected") != rejected or (
            rejected
            and (
                self.decision.transition_id != (self.closure_id or self.transition_id)
                or (not self.execution and self.status != TaskStatus.CANCELLED)
            )
        ):
            raise ValueError("거절한 승인과 저장된 종료 상태가 다릅니다.")
        return self


def check_message(
    status: TaskStatus, reason: CheckReason | None = None, execution: ExecutionState | None = None
) -> str:
    if execution and any(step.phone.entered_at for step in (*execution.history, execution)):
        return "추가 작업을 중지했습니다. 이미 시작한 작업의 결과는 별도 확인이 필요합니다."
    if reason == "rejected":
        return "요청을 거절했습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if reason == "resolved":
        return "제안의 원인이 해소되어 확인을 마쳤습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if reason == "display":
        return "이 앱에서 승인 조건을 모두 표시할 수 없어 중단했습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if reason == "stale":
        return "제안의 조건이 달라져 확인을 중단했습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if reason == "expired":
        return "응답 기한이 지나 확인을 중단했습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if reason == "followup_revoked":
        return ACCESS_GUIDANCE + " 전화하거나 일정을 바꾸지 않았어요."
    if reason in get_args(CheckIssue):
        # 기존 종료 기록은 안내 문구까지 다시 대조하므로 새 사유에만 적용한다.
        guidance = {
            "target_missing": "캘린더에서 옮길 예약 일정을 찾지 못했어요. 기존 예약이 캘린더에 등록돼 있는지 확인해 주세요.",
            "access_revoked": ACCESS_GUIDANCE,
            "source_unavailable": (
                "필요한 정보를 불러오지 못해 확인을 종료했어요. "
                "급한 예약은 예약처에 직접 문의해 주세요."
            ),
            "window_conflict": (
                "후보 시간대에 다른 일정이 겹쳐 이 조건으로는 제안하지 못했어요. "
                "다른 시간대를 확인해 주세요."
            ),
            "followup_limit": (
                "이번 요청의 처리 한도 안에서 캘린더 변경까지 마칠 수 없어 중단했어요. "
                "급한 예약은 예약처에 직접 문의해 주세요."
            ),
            "confirmation_unsupported": "지금 조건에서는 예약을 바로 확정할 수 없어요. 확정하려면 예약처에 직접 연락해 주세요.",
            "call_unsupported": "지금 조건에서는 전화로 문의하거나 예약을 확정할 수 없어요. 예약처에 직접 연락해 주세요.",
        }
        return guidance[reason] + " 전화하거나 일정을 바꾸지 않았어요."
    if reason == "unverified":
        return "처리 조건을 확인하지 못했습니다. 전화하거나 일정을 바꾸지 않았습니다."
    if status == TaskStatus.CANCELLED:
        return "확인을 중지했습니다."
    if status == TaskStatus.COMPLETED:
        return "확인을 마쳤습니다. 실행한 작업은 없습니다."
    return "처리 가능 여부를 확인하지 못했습니다. 실행한 작업은 없습니다."
