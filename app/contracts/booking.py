"""예약 승인 표시와 제공자별 근거. 앱에는 BookingApprovalView와 BookingViewState만 공개한다."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from ._base import Contract, NonBlank
from .action import Action
from .notification import (
    BookingApproval,
    BookingDecision,
    CalendarEvent,
    DisclosureField,
    NotificationFacts,
    Option,
    Proposal,
    TimeWindow,
)
from .result import ToolOutcome, ToolResult
from .task import Scope

DispatchState = Literal["not_sent", "sent", "unknown"]
BlockReason = Literal["stopped", "expired", "unsupported", "target_changed", "denied"]
ReadFailure = Literal["not_found", "unavailable", "incomplete", "revoked"]
Positive = Annotated[int, Field(strict=True, gt=0)]


class BookingReadError(Exception):
    """조회 실패를 빈 결과와 구분한다. 외부 응답 본문을 담지 않는다."""

    def __init__(self, code: ReadFailure):
        super().__init__(code)
        self.code = code


class StaleProblem(Exception):
    """원래 문제와의 연결이 사라져 해결 처리를 적용할 수 없다."""


class BookingSnapshot(Contract, frozen=True):
    """사용자가 본 조건과 제공자가 반환한 근거는 변경 없이 대조한다."""


class RecheckPolicy(BookingSnapshot):
    available_until: AwareDatetime
    min_interval_seconds: Positive
    max_attempts: int = Field(strict=True, ge=0)


def _check_call_limits(
    *,
    confirmation: bool,
    fields: tuple[DisclosureField, ...],
    windows: tuple[TimeWindow, ...],
    duration_minutes: int | None,
    dial_before: datetime,
    confirm_before: datetime | None,
) -> None:
    """앱이 표시하는 범위와 발신부가 받는 범위에 같은 조건을 적용한다."""
    if len(set(fields)) != len(fields):
        raise ValueError("같은 공개 항목을 중복 지정할 수 없습니다.")
    if not confirmation:
        if fields or confirm_before is not None:
            raise ValueError("문의에는 개인정보 제공이나 확정 기한을 지정할 수 없습니다.")
        return
    if confirm_before is None or dial_before > confirm_before:
        raise ValueError("확정 선택에는 발신 마감 이후 또는 같은 시각의 확정 마감이 필요합니다.")
    if duration_minutes is not None and not any(
        (w.end.astimezone(UTC) - w.start.astimezone(UTC)).total_seconds() >= duration_minutes * 60
        for w in windows
    ):
        raise ValueError("예약 전체를 포함하는 시간이 없습니다.")


class BookingApprovalView(BookingSnapshot):
    """승인 표시 버전 2. 사용자가 제출하는 값은 기존 BookingDecision만 받는다."""

    approval: BookingApproval
    allowed_options: tuple[Option, ...] = Field(min_length=1, max_length=2)
    reason: Literal["initial", "reconfirm", "alternative", "changed"]
    duration_minutes: Positive | None = None
    dial_before: AwareDatetime
    confirm_before: AwareDatetime | None = None
    calendar_before: AwareDatetime | None = None
    view_version: Positive

    @model_validator(mode="after")
    def check_limits(self) -> Self:
        if len(set(self.allowed_options)) != len(self.allowed_options):
            raise ValueError("승인 선택지가 중복됐습니다.")
        if self.reason == "reconfirm" and len(self.allowed_options) != 1:
            raise ValueError("재확인은 직전 선택 하나만 허용합니다.")
        confirm = "confirm_within_limits" in self.allowed_options
        calendar = self.approval.calendar_effect != "none"
        _check_call_limits(
            confirmation=confirm,
            fields=self.approval.disclosure_fields,
            windows=self.approval.allowed_windows,
            duration_minutes=self.duration_minutes,
            dial_before=self.dial_before,
            confirm_before=self.confirm_before,
        )
        if not confirm and calendar:
            raise ValueError("문의만 할 때는 일정을 반영할 수 없습니다.")
        if self.approval.expires_at > self.dial_before:
            raise ValueError("승인 입력 기한은 발신 마감보다 늦을 수 없습니다.")
        if calendar and self.duration_minutes is None:
            raise ValueError("일정 반영을 약속하려면 검증한 전체 길이를 표시해야 합니다.")
        if calendar != (self.calendar_before is not None):
            raise ValueError("일정을 반영할 때만 전송 마감이 필요합니다.")
        if self.reason == "alternative" and not confirm:
            raise ValueError("다른 시간으로 다시 전화하려면 확정 선택이 필요합니다.")
        if (
            self.calendar_before
            and self.confirm_before
            and self.calendar_before < self.confirm_before
        ):
            raise ValueError("일정 전송 마감이 확정 마감보다 이릅니다.")
        return self

    def accepts(self, decision: BookingDecision) -> bool:
        """표시한 선택과의 일치만 확인한다. 권한·만료·최초 접수는 Runtime이 검사한다."""
        return decision.approval_id == self.approval.approval_id and (
            not decision.approve or decision.option_id in self.allowed_options
        )


class BookingViewState(BookingSnapshot):
    """소유자가 조회하는 현재 승인과 이미 저장된 결정을 구분한다."""

    view_version: Positive
    current: BookingApprovalView | None = None
    latest_decision: BookingDecision | None = None

    @model_validator(mode="after")
    def check_current(self) -> Self:
        if self.current is None:
            return self
        if self.current.view_version != self.view_version:
            raise ValueError("승인과 실행의 표시 버전이 다릅니다.")
        previous = self.latest_decision
        if previous and previous.approval_id == self.current.approval.approval_id:
            raise ValueError("이미 결정된 승인을 다시 표시할 수 없습니다.")
        if previous and self.current.reason in ("initial", "changed"):
            raise ValueError("결정을 받은 뒤에는 최초 제시나 조건 교체로 돌아갈 수 없습니다.")
        if self.current.reason == "reconfirm":
            if (
                previous is None
                or not previous.approve
                or previous.option_id not in self.current.allowed_options
            ):
                raise ValueError("재확인할 직전 선택이 일치하지 않습니다.")
        if self.current.reason == "alternative":
            if previous is None or previous.option_id != "confirm_within_limits":
                raise ValueError("확정 요청 뒤에만 다른 조건을 승인할 수 있습니다.")
        return self

    def compare_to(
        self, previous: Self, *, run_id: UUID
    ) -> Literal["replace", "ignore", "refresh"]:
        """같은 실행의 표시만 비교한다. 내용이 상충하면 버튼을 잠그고 상세를 다시 읽는다."""
        for state in (previous, self):
            if state.current and state.current.approval.run_id != run_id:
                raise ValueError("다른 실행의 승인 상태입니다.")
        if self.view_version == previous.view_version:
            return "ignore" if self == previous else "refresh"
        if self.view_version < previous.view_version:
            return "ignore"
        return "replace"


# Interaction · 발신 조건과 통화 근거

Control = Literal[
    "destination",
    "dial_deadline",
    "inquiry_only",
    "disclosure",
    "target",
    "whole_window",
    "confirm_deadline",
    "stop",
]
Fact = Literal[
    "dispatch",
    "answer",
    "target_match",
    "effect",
    "interval",
    "confirmation_time",
    "deadline_proof",
]


class CallRequirements(BookingSnapshot):
    """지원 조회부터 발신까지 고정하는 한 선택의 조건."""

    branch_ref: NonBlank
    contact_ref: NonBlank
    service_ref: NonBlank
    target_ref: NonBlank | None = None
    mode: Option
    purpose: Literal["availability", "reschedule", "book"]
    windows: tuple[TimeWindow, ...] = Field(min_length=1)
    duration_minutes: Positive | None = None
    disclosure_fields: tuple[DisclosureField, ...]
    dial_before: AwareDatetime
    confirm_before: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_mode(self) -> Self:
        inquiry = self.mode == "inquire_only"
        if inquiry != (self.purpose == "availability"):
            raise ValueError("문의 전용 선택에는 시간 문의만 허용합니다.")
        if (self.target_ref is not None) != (self.purpose == "reschedule"):
            raise ValueError("기존 예약을 옮길 때만 변경 대상이 필요합니다.")
        _check_call_limits(
            confirmation=not inquiry,
            fields=self.disclosure_fields,
            windows=self.windows,
            duration_minutes=self.duration_minutes,
            dial_before=self.dial_before,
            confirm_before=self.confirm_before,
        )
        return self

    def allows_window(self, window: TimeWindow) -> bool:
        """승인한 길이와 일치하고 전체 예약이 한 구간 안에 있어야 한다."""
        start = window.start.astimezone(UTC)
        end = window.end.astimezone(UTC)
        if (
            self.duration_minutes is not None
            and (end - start).total_seconds() != self.duration_minutes * 60
        ):
            return False
        return any(w.start <= start < end <= w.end for w in self.windows)


class CallSupport(BookingSnapshot):
    status: Literal["supported", "unsupported", "unavailable"]
    enforces: tuple[Control, ...]
    reports: tuple[Fact, ...]
    valid_until: AwareDatetime
    recheck: RecheckPolicy | None = None

    def allows(
        self, requirements: CallRequirements, now: datetime, *, during_call: bool = False
    ) -> bool:
        """발화 전에 강제할 수 있는 조건과 사후 입증 가능한 사실을 모두 검사한다."""
        if (
            self.status != "supported"
            or now >= self.valid_until
            or (not during_call and now >= requirements.dial_before)
            or not self.recheck
            or not self.recheck.max_attempts
            or now >= self.recheck.available_until
        ):
            return False
        controls = {"destination", "dial_deadline", "stop", "disclosure"}
        facts = {"dispatch"}
        if requirements.mode == "inquire_only":
            controls.add("inquiry_only")
            facts.add("answer")
        else:
            if requirements.confirm_before is None or now >= requirements.confirm_before:
                return False
            controls.update(("target", "whole_window", "confirm_deadline"))
            facts.update(("target_match", "effect", "interval"))
            if not {"confirmation_time", "deadline_proof"}.intersection(self.reports):
                return False
        return controls.issubset(self.enforces) and facts.issubset(self.reports)


class DisclosureRef(BookingSnapshot):
    field: DisclosureField
    value_ref: NonBlank = Field(repr=False)


class DisclosurePermission(BookingSnapshot):
    """신뢰하는 보관소에서 확인한 본인 정보의 사용 근거. 실제 값은 전달하지 않는다."""

    owner: Scope
    disclosure: DisclosureRef
    source: Literal["request", "profile"]
    about_user: StrictBool
    branch_ref: NonBlank
    contact_ref: NonBlank
    service_ref: NonBlank
    purpose: Literal["reschedule", "book"]
    permitted: StrictBool
    valid_until: AwareDatetime


class ApprovedCall(BookingSnapshot):
    requirements: CallRequirements
    disclosures: tuple[DisclosureRef, ...]

    @model_validator(mode="after")
    def check_disclosures(self) -> Self:
        fields = [item.field for item in self.disclosures]
        if sorted(fields) != sorted(self.requirements.disclosure_fields):
            raise ValueError("승인한 각 항목에 해당하는 참조가 하나씩 필요합니다.")
        if len({item.value_ref for item in self.disclosures}) != len(fields):
            raise ValueError("항목마다 독립적인 값 참조가 필요합니다.")
        return self

    def matches_choice(
        self, view: BookingApprovalView, decision: BookingDecision, *, decided_at: datetime
    ) -> bool:
        """선택과 발신 요청을 대조한다. 현재 A와 최초 결정의 원자적 저장은 Runtime 소관이다."""
        return (
            decision.approve
            and view.accepts(decision)
            and decision.option_id == self.requirements.mode
            and decided_at < view.approval.expires_at
            and self.matches_view(view)
        )

    def matches_view(self, view: BookingApprovalView) -> bool:
        """표시할 버튼마다 지원을 확인한 요청 조건과 일치해야 한다."""
        req = self.requirements
        if (
            req.mode not in view.allowed_options
            or req.dial_before != view.dial_before
            or req.windows != view.approval.allowed_windows
        ):
            return False
        if req.mode == "inquire_only":
            return True  # check_mode에서 예약 키, 개인정보, 확정 마감을 이미 배제했다.
        if view.approval.calendar_effect == "update" and req.purpose != "reschedule":
            return False
        if view.approval.calendar_effect == "create" and req.purpose != "book":
            return False
        return (
            req.disclosure_fields == view.approval.disclosure_fields
            and req.duration_minutes == view.duration_minutes
            and req.confirm_before == view.confirm_before
        )

    def permits_disclosure(
        self, owner: Scope, permissions: tuple[DisclosurePermission, ...], now: datetime
    ) -> bool:
        """표시 전과 발신 직전에 해당 요청에 필요한 항목만 독립적으로 조회해 대조한다."""
        req = self.requirements
        return (
            len(permissions) == len(self.disclosures)
            and {p.disclosure for p in permissions} == set(self.disclosures)
            and all(
                p.owner == owner
                and p.about_user
                and p.permitted
                and p.branch_ref == req.branch_ref
                and p.contact_ref == req.contact_ref
                and p.service_ref == req.service_ref
                and p.purpose == req.purpose
                and now < p.valid_until
                for p in permissions
            )
        )


class DeadlineProof(BookingSnapshot):
    operation_id: UUID
    report_ref: NonBlank
    report_version: Positive
    confirm_before: AwareDatetime
    evidence_ref: NonBlank


class CallEvidence(BookingSnapshot):
    """미확인·기한 위반도 보존한다. 발신과 예약 변경은 별개다."""

    dispatch: DispatchState
    report: Literal["pending", "final", "unavailable"]
    reason: BlockReason | None = None
    operation_id: UUID | None = None
    report_ref: NonBlank | None = None
    report_version: Positive | None = None
    target_match: Literal["same", "different", "unknown"]
    effect: Literal["rescheduled", "booked", "unchanged", "unknown"]
    answer: Literal["answered", "alternatives", "declined", "needs_user", "unknown"]
    alternatives: tuple[AwareDatetime, ...]
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    confirmed_at: AwareDatetime | None = None
    proof: DeadlineProof | None = None

    @model_validator(mode="after")
    def check_report(self) -> Self:
        if self.dispatch == "not_sent" and (not self.reason or self.report != "unavailable"):
            raise ValueError("미발신에는 차단 근거가 필요하며 통화 보고를 받을 수 없습니다.")
        if self.reason and self.dispatch != "not_sent":
            raise ValueError("미발신이 확인된 경우에만 차단 사유를 지정합니다.")
        if self.report != "final":
            if (
                self.target_match != "unknown"
                or self.effect != "unknown"
                or self.answer != "unknown"
                or self.alternatives
                or self.start
                or self.end
                or self.confirmed_at
                or self.proof
                or self.operation_id
                or self.report_ref
                or self.report_version
            ):
                raise ValueError("최종 보고 전에는 통화 사실을 채울 수 없습니다.")
            return self
        if (
            self.dispatch != "sent"
            or not self.operation_id
            or not self.report_ref
            or not self.report_version
        ):
            raise ValueError("최종 보고에는 원래 발신 ID와 보고 참조 및 버전이 필요합니다.")
        if self.answer == "alternatives" and not self.alternatives:
            raise ValueError("대안 답변에는 후보 시각이 필요합니다.")
        if self.effect in ("rescheduled", "booked"):
            if self.answer not in ("answered", "unknown"):
                raise ValueError("예약 변경과 양립할 수 없는 통화 답변입니다.")
        elif self.start or self.end or self.confirmed_at or self.proof:
            raise ValueError("실제 예약 변경 없이 확정 구간이나 증거를 지정할 수 없습니다.")
        if self.end is not None and (self.start is None or self.end <= self.start):
            raise ValueError("예약 종료는 시작보다 뒤여야 합니다.")
        if self.proof and (
            self.proof.operation_id != self.operation_id
            or self.proof.report_ref != self.report_ref
            or self.proof.report_version != self.report_version
        ):
            raise ValueError("확정 기한 증거가 다른 보고를 가리킵니다.")
        return self

    def tool_outcome(self) -> ToolOutcome:
        """전화 도구의 공통 결과. 일정 변경 자격은 원래 승인과 별도로 대조한다."""
        if self.dispatch == "not_sent":
            return ToolOutcome.FAILED
        if self.report != "final":
            return ToolOutcome.UNKNOWN
        if self.answer == "declined":
            return ToolOutcome.FAILED
        if self.answer in ("alternatives", "needs_user"):
            return ToolOutcome.PARTIAL
        if self.effect in ("booked", "rescheduled"):
            return ToolOutcome.SUCCEEDED if self.start else ToolOutcome.UNKNOWN
        return ToolOutcome.SUCCEEDED if self.answer == "answered" else ToolOutcome.UNKNOWN

    def for_model(self) -> dict:
        """검증 뒤 모델에 보여 줄 관측 사실. 내부 ID와 증빙 참조는 전달하지 않는다."""
        return self.model_dump(
            mode="json",
            include={
                "dispatch",
                "report",
                "reason",
                "target_match",
                "effect",
                "answer",
                "alternatives",
                "start",
                "end",
                "confirmed_at",
            },
            exclude_none=True,
        )

    @classmethod
    def from_result(cls, action: Action, result: ToolResult) -> Self:
        """정상 발신과 복구 응답 모두 원래 작업 및 마감에 연결해 읽는다."""
        if result.operation_id != action.operation_id:
            raise ValueError("전화 작업 ID가 일치하지 않습니다.")
        if set(result.data) != {"booking_call"}:
            raise ValueError("예약 전화에는 검증할 보고만 담을 수 있습니다.")
        evidence = cls.model_validate(result.data.get("booking_call"))
        if result.execution_confirmed != (evidence.dispatch == "sent"):
            raise ValueError("발신 확인과 통화 보고가 일치하지 않습니다.")
        if evidence.operation_id is not None and evidence.operation_id != action.operation_id:
            raise ValueError("보고가 원래 전화 작업과 일치하지 않습니다.")
        if result.outcome != evidence.tool_outcome():
            raise ValueError("전화 도구 결과와 보고 내용이 다릅니다.")
        call = ApprovedCall.model_validate(action.arguments)
        if evidence.proof and (
            evidence.proof.operation_id != action.operation_id
            or evidence.proof.confirm_before != call.requirements.confirm_before
        ):
            raise ValueError("확정 기한 증거가 원래 전화 작업의 조건과 다릅니다.")
        return evidence

    def meets_deadline(self, action: Action) -> bool:
        """보고 시각 대신 실제 확정 시각이나 같은 발신의 검증된 기한 준수 증거를 쓴다."""
        deadline = ApprovedCall.model_validate(action.arguments).requirements.confirm_before
        if deadline is None or self.operation_id != action.operation_id:
            return False
        if self.proof and (
            self.proof.operation_id != action.operation_id
            or self.proof.confirm_before != deadline
            or self.proof.report_ref != self.report_ref
            or self.proof.report_version != self.report_version
        ):
            return False
        if self.confirmed_at is not None:
            return self.confirmed_at < deadline
        return self.proof is not None

    def confirmed_window(
        self, action: Action, *, entered_at: datetime, observed_at: datetime
    ) -> TimeWindow | None:
        """원래 전화의 승인 범위에서 검증된 구간만 반환한다. 후속 실행을 허가하지 않는다."""
        req = ApprovedCall.model_validate(action.arguments).requirements
        if (
            self.report != "final"
            or self.target_match != "same"
            or self.effect != {"reschedule": "rescheduled", "book": "booked"}.get(req.purpose)
            or not self.start
            or entered_at >= req.dial_before
            or observed_at < entered_at
            or (self.confirmed_at and not entered_at <= self.confirmed_at <= observed_at)
            or not self.meets_deadline(action)
        ):
            return None
        end = self.end
        if end is None:
            if req.duration_minutes is None:
                return None
            end = self.start.astimezone(UTC) + timedelta(minutes=req.duration_minutes)
        window = TimeWindow(start=self.start, end=end)
        return window if req.allows_window(window) else None

    def supports_alternative(self, previous: Action, requested: CallRequirements) -> bool:
        """기존 예약 유지와 새 후보를 함께 보고한 경우에만 재통화 조건을 대조한다."""
        original = ApprovedCall.model_validate(previous.arguments).requirements
        if (
            self.operation_id != previous.operation_id
            or self.target_match != "same"
            or self.effect != "unchanged"
            or self.answer != "alternatives"
            or original.purpose != "reschedule"
            or requested.purpose != "reschedule"
            or requested.target_ref != original.target_ref
            or requested.branch_ref != original.branch_ref
            or requested.service_ref != original.service_ref
            or requested.duration_minutes is None
        ):
            return False
        return all(
            window.start in self.alternatives
            and requested.allows_window(window)
            and not any(w.start <= window.start and window.end <= w.end for w in original.windows)
            for window in requested.windows
        )


# Integration · 대상과 일정 원본

CalendarField = Literal["start", "end"]


def _unique(fields: tuple[CalendarField, ...]) -> tuple[CalendarField, ...]:
    if len(set(fields)) != len(fields):
        raise ValueError("수정 필드가 중복됐습니다.")
    return fields


CalendarFields = Annotated[tuple[CalendarField, ...], AfterValidator(_unique)]


class AccountChoice(BookingSnapshot):
    account_id: UUID
    label: NonBlank
    writable_fields: CalendarFields


class TargetRefs(BookingSnapshot):
    branch_ref: NonBlank
    contact_ref: NonBlank
    service_ref: NonBlank
    target_ref: NonBlank | None = None
    booking_ref: NonBlank | None = None
    account_id: UUID | None = None
    event_id: NonBlank | None = None

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        if (self.account_id is None) != (self.event_id is None):
            raise ValueError("일정 참조에는 계정과 일정 ID가 모두 필요합니다.")
        return self


class TargetQuery(BookingSnapshot):
    resource_id: NonBlank
    candidate_event_id: NonBlank | None = None
    previous: TargetRefs | None = None


class DurationEvidence(BookingSnapshot):
    minutes: Positive
    source: Literal["provider", "booking", "calendar"]
    applies_to_new_slot: StrictBool
    source_ref: NonBlank

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.source == "calendar" and self.applies_to_new_slot:
            raise ValueError("기존 일정 길이만으로 새 예약 길이를 확정할 수 없습니다.")
        return self


class CalendarSupport(BookingSnapshot):
    conditional_revision: StrictBool
    stop_before_send: StrictBool
    verify_interval: StrictBool
    recheck: RecheckPolicy

    def can_update(self, at: datetime) -> bool:
        return (
            self.conditional_revision
            and self.stop_before_send
            and self.verify_interval
            and self.recheck.max_attempts > 0
            and at < self.recheck.available_until
        )


class TargetCandidate(BookingSnapshot):
    refs: TargetRefs
    destination: NonBlank
    relation: Literal["same", "different", "unknown", "first"]
    event: CalendarEvent | None = None
    writable_fields: CalendarFields
    duration: DurationEvidence | None = None
    calendar_support: CalendarSupport | None = None

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.event and self.refs.event_id != self.event.event_id:
            raise ValueError("예약에 연결된 일정과 조회한 일정이 다릅니다.")
        if self.writable_fields and self.event is None:
            raise ValueError("수정할 일정이 없습니다.")
        return self

    def matches_call(self, req: CallRequirements) -> bool:
        """예약 참조를 전송하지 않는 문의도 지점·연락처 버전·서비스를 고정한다."""
        if (
            self.relation not in ("first", "same")
            or self.refs.branch_ref != req.branch_ref
            or self.refs.contact_ref != req.contact_ref
            or self.refs.service_ref != req.service_ref
        ):
            return False
        if req.purpose == "reschedule" and self.refs.target_ref != req.target_ref:
            return False
        if req.purpose == "book" and (self.refs.target_ref or self.refs.booking_ref):
            return False
        if req.mode == "inquire_only" or req.duration_minutes is None:
            return True
        return (
            self.duration is not None
            and self.duration.applies_to_new_slot
            and self.duration.minutes == req.duration_minutes
        )

    def matches_update(self, request: dict | None, confirmed: TimeWindow) -> bool:
        """별도로 제안된 변경의 대상과 구간만 대조한다. 실행권과 원본 버전은 별도 검사한다."""
        if (
            not self.event
            or not self.refs.target_ref
            or not isinstance(request, dict)
            or set(request) != {"event_id", "changes"}
            or request["event_id"] != self.event.event_id
            or not isinstance(request["changes"], dict)
            or not all(isinstance(v, str) for v in request["changes"].values())
        ):
            return False
        try:
            return TimeWindow.model_validate(request["changes"]) == confirmed
        except ValueError:
            return False


class TargetInspection(BookingSnapshot):
    status: Literal["unique", "multiple", "missing", "unverified"]
    candidates: tuple[TargetCandidate, ...]
    checked_at: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def check_candidates(self) -> Self:
        count = len(self.candidates)
        if self.valid_until <= self.checked_at:
            raise ValueError("조회 근거의 유효 기한이 지났습니다.")
        if count == 0 and self.status in ("missing", "unverified"):
            return self
        if not count or self.status != ("unique" if count == 1 else "multiple"):
            raise ValueError("조회 상태와 후보 수가 일치하지 않습니다.")
        return self


class DialDestination(BookingSnapshot):
    """승인된 전화 한 건의 전용 발신부에서만 번호를 읽는다."""

    branch_ref: NonBlank
    contact_ref: NonBlank
    phone_number: NonBlank = Field(repr=False, exclude=True)


class CalendarResult(BookingSnapshot):
    """전송 응답에서 원본 일정과 외부 오류를 제거한 불변 요약."""

    operation_id: UUID
    outcome: ToolOutcome
    execution_confirmed: StrictBool = False


class CalendarDispatch(BookingSnapshot):
    dispatch: DispatchState
    result: CalendarResult
    reason: BlockReason | None = None

    @field_validator("result", mode="before")
    @classmethod
    def summarize(cls, result):
        if isinstance(result, ToolResult):
            return result.model_dump(include={"operation_id", "outcome", "execution_confirmed"})
        return result

    def for_record(self, action: Action) -> ToolResult:
        """실행권 최초 제출에 사용할 최소 결과만 만든다."""
        if self.result.operation_id != action.operation_id:
            raise ValueError("원래 일정 작업과 변경 응답이 다릅니다.")
        return ToolResult(operation_id=action.operation_id, outcome=self.result.outcome)

    @model_validator(mode="after")
    def check_dispatch(self) -> Self:
        outcome = self.result.outcome
        if self.dispatch == "not_sent":
            if not self.reason or outcome != ToolOutcome.FAILED or self.result.execution_confirmed:
                raise ValueError("미전송에는 차단 사유와 실패 결과가 필요합니다.")
        elif self.reason:
            raise ValueError("전송 전 차단된 경우에만 차단 사유를 남깁니다.")
        elif self.dispatch == "unknown":
            if outcome != ToolOutcome.UNKNOWN or self.result.execution_confirmed:
                raise ValueError("전송이 불명확하면 실행과 결과를 확정할 수 없습니다.")
        elif outcome == ToolOutcome.PARTIAL:
            raise ValueError("하나의 일정 구간은 부분 변경하지 않습니다.")
        return self


# Proactivity · 제안과 알림 인계

HoldReason = Literal["accepted", "uncertain"]
HoldState = Literal["clear", "unknown", HoldReason]
HoldStatus = Literal["held", "already_held", "stale"]
HandoffStatus = Literal["accepted", "not_accepted", "unknown", "rejected"]


class ProposalSource(BookingSnapshot):
    event_id: UUID
    resource_id: NonBlank
    revision: NonBlank
    source: NonBlank
    occurred_at: AwareDatetime
    facts: NotificationFacts


class ConflictRef(BookingSnapshot):
    """예약과 겹친 일정의 참조. 변경할 일정은 별도로 확인한다."""

    account_id: UUID
    event_id: NonBlank
    revision: NonBlank


class ProposalEvidence(BookingSnapshot):
    proposal: Proposal
    state: Literal["active", "resolved", "expired", "superseded"]
    problem_ref: NonBlank
    problem_started_at: AwareDatetime
    basis_revision: NonBlank
    hold_state: HoldState
    source: ProposalSource | None = None
    conflict: ConflictRef | None = None
    reoffer_until: AwareDatetime
    reference_until: AwareDatetime
    history_complete_since: AwareDatetime | None = None
    history_complete_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        start, end = self.history_complete_since, self.history_complete_until
        if (start is None) != (end is None) or (start is not None and end <= start):
            raise ValueError("이력 보장 구간은 비우거나 시작과 끝을 순서대로 지정하세요.")
        if self.proposal.kind == "deadline_approaching" and self.conflict is not None:
            raise ValueError("마감 제안에 충돌 일정을 넣을 수 없습니다.")
        if self.source and self.problem_started_at > self.source.occurred_at:
            raise ValueError("원래 문제의 시작은 원인 이벤트보다 늦을 수 없습니다.")
        if self.state == "active":
            if self.hold_state == "clear" and start is None:
                raise ValueError("보장된 이력 없이 재안내가 가능하다고 판단할 수 없습니다.")
            if self.hold_state == "clear" and start > self.problem_started_at:
                # 재안내 문자 직전의 이력만으로는 최초 요청임을 증명할 수 없다.
                object.__setattr__(self, "hold_state", "unknown")
            if self.source is None:
                raise ValueError("활성 제안에는 원인 이벤트가 필요합니다.")
            if self.proposal.kind == "schedule_conflict":
                if self.source.facts.starts_at is None or self.conflict is None:
                    raise ValueError("예약 시작 시각과 충돌한 일정이 필요합니다.")
            elif self.source.facts.deadline is None:
                raise ValueError("마감 시각이 필요합니다.")
        return self

    def can_start(self, now: datetime) -> bool:
        """신규 접수용 검사. 이미 접수된 실행의 재검사에는 사용하지 않는다."""
        return (
            self.state == "active"
            and self.hold_state == "clear"
            and self.source is not None
            and self.history_complete_since is not None
            and self.history_complete_until is not None
            and self.history_complete_since
            <= self.problem_started_at
            <= self.source.occurred_at
            <= now
            and now
            < min(self.history_complete_until, self.proposal.expires_at, self.reference_until)
        )


class HandoffKey(BookingSnapshot):
    kind: Literal["approval", "result"]
    reference_id: UUID
    result_version: Positive | None = None

    @model_validator(mode="after")
    def check_version(self) -> Self:
        if (self.kind == "result") != (self.result_version is not None):
            raise ValueError("결과 알림에만 양의 정수 버전이 필요합니다.")
        return self


class HandoffReceipt(BookingSnapshot):
    key: HandoffKey
    status: HandoffStatus
    lookup_until: AwareDatetime
