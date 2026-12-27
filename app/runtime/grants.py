"""저장된 승인안에서 선택 한 가지의 권한을 만든다. 사용 횟수는 진입 시 별도로 기록한다."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.contracts import Action, BookingDecision, Scope, TimeWindow
from app.contracts._base import Contract, NonBlank
from app.contracts.booking import ApprovedCall, CallEvidence, CallRequirements

from .check_approval import Digest, SavedCandidate
from .completion import CompletionReview, Fact, review_completion


class ExecutionRequest(Contract, frozen=True):
    """첫 발신 P의 고정 조건. 연락처와 제공할 값의 원문은 담지 않는다."""

    operation_id: UUID
    requirements: CallRequirements
    max_calls: int = Field(default=1, strict=True, ge=1, le=1)
    max_confirmations: int = Field(strict=True, ge=0, le=1)


class CalendarPromise(Contract, frozen=True):
    """P의 확정 구간이 검증된 뒤 별도 요청으로 허용할 수정 범위. 작업 ID는 아직 없다."""

    account_id: UUID
    event_id: NonBlank
    expected_revision: NonBlank
    fields: tuple[Literal["start"], Literal["end"]] = ("start", "end")
    interval_source: Literal["verified_reschedule"] = "verified_reschedule"
    send_before: AwareDatetime
    max_updates: int = Field(default=1, strict=True, ge=1, le=1)


class Grant(Contract, frozen=True):
    """항목은 원래 P와 효과(phone, calendar)로 구별한다. 같은 선택의 복원은 한도를 늘리지 않는다."""

    run_id: UUID
    approval_id: UUID
    task_id: UUID
    owner: Scope
    account_id: UUID
    basis_digest: Digest
    target_digest: Digest
    phone: ExecutionRequest
    calendar: CalendarPromise | None

    @model_validator(mode="after")
    def check_effects(self) -> Self:
        req = self.phone.requirements
        confirm = req.mode == "confirm_within_limits"
        if self.owner.account_id not in (None, self.account_id):
            raise ValueError("조회 범위와 승인 계정이 다릅니다.")
        if self.phone.max_confirmations != int(confirm) or (not confirm and req.duration_minutes):
            raise ValueError("선택한 통화 방식과 확정 범위가 다릅니다.")
        if self.calendar and (
            req.purpose != "reschedule"
            or not req.duration_minutes
            or not req.confirm_before
            or self.calendar.send_before < req.confirm_before
            or self.account_id != self.calendar.account_id
        ):
            raise ValueError("예약 변경과 연결되지 않은 일정 수정입니다.")
        return self


def select_option(
    candidate: SavedCandidate, decision: BookingDecision, now: datetime
) -> Grant | None:
    """최신 근거와 대조한 승인안만 받는다. 거절에는 발신 요청을 만들지 않는다."""
    view = candidate.view
    approval = view.approval
    candidate.check_terms()
    view.check_limits()
    decision.check_option()
    if (
        not view.accepts(decision)
        or now.utcoffset() is None
        or now >= approval.expires_at
        or candidate.owner.account_id not in (None, candidate.account_id)
    ):
        raise ValueError("현재 승인할 수 있는 대상과 선택이 아닙니다.")
    if not decision.approve:
        return None
    return _selected_grant(candidate, decision)


def _selected_grant(candidate: SavedCandidate, decision: BookingDecision) -> Grant:
    view = candidate.view
    approval = view.approval
    refs = candidate.target_refs
    confirm = decision.option_id == "confirm_within_limits"
    purpose = "reschedule" if refs.target_ref else "book"
    requirements = CallRequirements(
        branch_ref=refs.branch_ref,
        contact_ref=refs.contact_ref,
        service_ref=refs.service_ref,
        mode=decision.option_id,
        purpose=purpose if confirm else "availability",
        target_ref=refs.target_ref if confirm else None,
        windows=approval.allowed_windows,
        duration_minutes=view.duration_minutes if confirm else None,
        disclosure_fields=approval.disclosure_fields if confirm else (),
        dial_before=view.dial_before,
        confirm_before=view.confirm_before if confirm else None,
    )
    calendar = None
    if confirm and view.calendar_before:
        calendar = CalendarPromise(
            account_id=candidate.account_id,
            event_id=refs.event_id,
            expected_revision=candidate.event_revision,
            send_before=view.calendar_before,
        )
    return Grant(
        run_id=approval.run_id,
        approval_id=approval.approval_id,
        task_id=candidate.task_id,
        owner=candidate.owner,
        account_id=candidate.account_id,
        basis_digest=candidate.basis_digest,
        target_digest=candidate.target_digest,
        phone=ExecutionRequest(
            operation_id=candidate.operation_id,
            requirements=requirements,
            max_confirmations=int(confirm),
        ),
        calendar=calendar,
    )


def calendar_promise(grant: Grant, candidate: SavedCandidate) -> CalendarPromise:
    """이미 결정된 항목을 대조한다. 일정 반영에는 승인 입력 마감을 다시 적용하지 않는다."""
    decision = BookingDecision(
        approval_id=grant.approval_id, approve=True, option_id="confirm_within_limits"
    )
    candidate.check_terms()
    candidate.view.check_limits()
    if (
        not grant.calendar
        or not candidate.view.accepts(decision)
        or grant != _selected_grant(candidate, decision)
    ):
        raise ValueError("같은 승인에서 허용한 일정 변경이 아닙니다.")
    return grant.calendar


def authorize_request(
    grant: Grant,
    candidate: SavedCandidate,
    phone_action: Action,
    evidence: CallEvidence,
    arguments: dict,
    now: datetime,
    *,
    operation_id: UUID,
    entered_at: datetime,
    observed_at: datetime,
) -> Action:
    """모델이 따로 요청한 구간만 심사한다. 계정·대상·버전과 실제 시각은 서버가 고정한다."""
    promise = calendar_promise(grant, candidate)
    evidence.check_report()
    if (
        operation_id == grant.phone.operation_id
        or phone_action.operation_id != grant.phone.operation_id
        or phone_action.task_id != grant.task_id
        or phone_action.scope != grant.owner
        or phone_action.tool_name != candidate.phone_tool
        or phone_action.expected_revision is not None
        or ApprovedCall.model_validate(phone_action.arguments).requirements
        != grant.phone.requirements
        or any(at.utcoffset() is None for at in (entered_at, observed_at, now))
        or not observed_at <= now < promise.send_before
    ):
        raise ValueError("원래 통화의 승인 범위 또는 일정 반영 기한과 다릅니다.")
    confirmed = evidence.confirmed_window(
        phone_action, entered_at=entered_at, observed_at=observed_at
    )
    if (
        not confirmed
        or not isinstance(arguments, dict)
        or set(arguments) != {"start", "end"}
        or not all(isinstance(v, str) and "T" in v for v in arguments.values())
        or TimeWindow.model_validate(arguments) != confirmed
    ):
        raise ValueError("확정된 전체 예약 구간과 일치하는 요청이 필요합니다.")
    return Action(
        operation_id=operation_id,
        task_id=grant.task_id,
        scope=grant.owner.model_copy(update={"account_id": promise.account_id}),
        tool_name="update_booking_calendar",
        expected_revision=promise.expected_revision,
        arguments={"event_id": promise.event_id, "changes": confirmed.model_dump(mode="json")},
    )


def review_grant(
    grant: Grant | None,
    *,
    version: int,
    confirmed: bool,
    answered: bool = False,
    phone_unknown: bool = False,
    calendar: Literal["not_requested", "updated", "failed", "unknown"] = "not_requested",
    can_repair: bool = False,
    waiting: bool = False,
) -> CompletionReview:
    """선택한 약속만 대조한다. 확정이 입증된 경우에만 일정 변경이 필수다."""
    if grant is None:
        return review_completion(
            version=version, facts={"check": "unknown" if phone_unknown else "met"}, waiting=waiting
        )
    inquiry = grant.phone.requirements.mode == "inquire_only"
    satisfied = answered and not confirmed if inquiry else confirmed
    facts: dict[str, Fact] = {
        "phone": "unknown" if phone_unknown else "met" if satisfied else "failed",
        "calendar": "excluded",
    }
    if grant.calendar and facts["phone"] == "met":
        facts["calendar"] = {
            "not_requested": "missing",
            "updated": "met",
            "failed": "failed",
            "unknown": "unknown",
        }[calendar]
    return review_completion(
        version=version,
        facts=facts,
        can_repair=can_repair,
        waiting=waiting,
        hint="예약 변경은 확인했습니다. 약속한 일정 반영은 아직 요청하지 않았습니다.",
    )
