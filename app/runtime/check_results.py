"""승인된 요청과 같은 작업의 근거에서만 조회·알림에 사용할 결과를 만든다."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from app.contracts import (
    BookingResult,
    ResultPreview,
    TaskResult,
    TaskStatus,
    TimeWindow,
    ToolOutcome,
)
from app.contracts.booking import CallEvidence, CallRequirements

from .check_state import (
    ACCESS_GUIDANCE,
    ApprovedStep,
    CheckReason,
    CheckRef,
    ClosedCheck,
    ExecutionState,
    check_message,
)
from .completion import CompletionReview
from .grants import review_grant
from .previews import RunPreviews
from .state import CheckFailure

if TYPE_CHECKING:
    from .check_requests import CheckInputs


# (지금 문구, 이전 문구). 종료 기록은 문구까지 다시 대조하므로, 그냥 바꾸면 배포 전에 끝난 실행이
# 격리된다. 실행의 보관 기한은 2시간이다. 배포하고 그만큼 지나면 이전 문구를 지워도 된다.
_REWORDED = (
    ("지금은 전화를 걸 수 없어요.", "승인한 방식으로 전화할 수 없어요."),
    ("Iris 일정", "Hearts 일정"),
    ("Iris 일정에도 같은 시간으로 표시돼요.", "캘린더에도 같은 시간으로 표시돼요."),
    (
        "Iris 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요.",
        "캘린더 일정은 바꾸지 않았어요.",
    ),
    ("분으로 ", "분로 "),
)


class Projection(BaseModel, extra="forbid", frozen=True):
    result: TaskResult
    booking: BookingResult | None
    preview: ResultPreview
    resolve: bool
    missing: tuple[str, ...]

    def digest(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


def _time(at: datetime) -> str:
    local = at.astimezone(ZoneInfo("Asia/Seoul"))
    day = "월화수목금토일"[local.weekday()]
    period = "오전" if local.hour < 12 else "오후"
    minute = f" {local.minute}분" if local.minute else ""
    return f"{local.month}월 {local.day}일 {day}요일 {period} {local.hour % 12 or 12}시{minute}"


def _to(at: datetime) -> str:
    """'10시로', '10시 30분으로'처럼 받침에 맞는 조사를 붙인다."""
    said = _time(at)
    return said + ("으로" if said.endswith("분") else "로")


def _options(evidence: CallEvidence) -> str:
    if not evidence.alternatives:
        return ""
    # 표시 문구만 짧게 만든다. 실제 후보는 구조화된 결과에 모두 보존한다.
    times = ", ".join(_time(t) for t in evidence.alternatives[:3])
    return f" 안내받은 시간은 {times}입니다."


def _invalid_change(step: ApprovedStep, evidence: CallEvidence) -> str | None:
    """제공자 참조가 만료돼도 저장한 보고와 승인 조건에서 확정 근거를 재검사한다."""
    req = step.grant.phone.requirements
    entered, observed = step.phone.entered_at, step.phone.observed_at
    if req.mode == "inquire_only":
        return "가능한 시간만 문의하도록 승인했어요."
    if evidence.target_match != "same" or evidence.effect != (
        "rescheduled" if req.purpose == "reschedule" else "booked"
    ):
        return "승인한 예약과 같은 대상인지 확인하지 못했어요."
    if evidence.confirmed_at is not None:
        if not entered <= evidence.confirmed_at <= observed:
            return "실제로 확정한 시각을 확인하지 못했어요."
        if evidence.confirmed_at >= req.confirm_before:
            return "확정 기한이 지났어요."
    elif not evidence.proof:
        return "기한 안에 확정됐는지 확인하지 못했어요."
    if evidence.proof and evidence.proof.confirm_before != req.confirm_before:
        return "확정 기한의 근거가 승인 조건과 달라요."
    if not evidence.start:
        return "확정된 예약 시각을 확인하지 못했어요."
    if not any(w.start <= evidence.start < w.end for w in req.windows):
        return "승인한 시간대를 벗어났어요."
    return None


def _calendar(execution: ExecutionState, window: TimeWindow) -> tuple[str, str]:
    from .check_calendar import _bound_window
    from .check_execution import _digest

    step = execution.calendar
    if step is None or step.entered_at is None:
        if execution.blocked == "unclean_restart":
            return "failed", "작업이 예기치 않게 중단돼 캘린더 수정 요청을 보내지 않았어요."
        return "failed", "캘린더 수정 요청을 보내지 않았어요."
    try:
        step.check_step()
        promise, requested = _bound_window(step.action, execution.grant, execution.candidate)
        matches = (
            step.action_digest == _digest(step.action)
            and requested == window
            and execution.phone.observed_at <= step.entered_at < promise.send_before
        )
    except ValueError:
        matches = False
    if matches and step.dispatch == "not_sent":
        return "failed", "캘린더 수정 요청을 보내지 않았어요."
    if matches and step.outcome == ToolOutcome.FAILED:
        return "failed", "캘린더에 반영하지 못했어요."
    if (
        matches
        and step.outcome == ToolOutcome.SUCCEEDED
        and step.recheck
        and step.observed_at < step.recheck.available_until
    ):
        # 최초 변경 응답만으로는 성공을 저장하지 않는다. 원본의 전체 구간이 일치한 경우다.
        # 옮긴 곳은 Iris 일정뿐이다. 같은 예약을 Google 캘린더에도 적어 둔 사용자는 직접 고쳐야 한다.
        return "updated", "Iris 일정에도 같은 시간으로 표시돼요."
    return "unknown", "캘린더에 반영됐는지는 확인하지 못했어요."


def _change(execution: ExecutionState, evidence: CallEvidence) -> BookingResult:
    req = execution.grant.phone.requirements
    invalid = _invalid_change(execution, evidence)
    start, end = evidence.start, evidence.end
    window = None
    if not invalid:
        # 일정 수정이 없는 신규 예약은 확인한 시작 시각만으로도 결과를 안내한다.
        try:
            if not end and req.duration_minutes:
                end = start.astimezone(UTC) + timedelta(minutes=req.duration_minutes)
            if end:
                window = TimeWindow(start=start, end=end)
                if not req.allows_window(window):
                    invalid = "예약 전체 구간이 승인한 조건과 달라요."
            elif execution.grant.calendar:
                invalid = "예약의 종료 시각을 확인하지 못했어요."
        except (ValueError, OverflowError):
            invalid = "예약 전체 구간을 확인하지 못했어요."
    if invalid:
        when = f"{_to(start)} " if start else ""
        change = "예약을 옮겼다고" if evidence.effect == "rescheduled" else "새로 예약했다고"
        return BookingResult(
            outcome="UNKNOWN",
            summary=f"{when}{change} 연락받았어요. {invalid} 예약처에 확인해 주세요.",
        )

    calendar = "not_requested"
    if req.purpose == "reschedule":
        summary = f"예약을 {_to(start)} 옮겼어요."
    else:
        summary = f"{_to(start)} 예약을 확정했어요."
    if execution.grant.calendar and window:
        calendar, notice = _calendar(execution, window)
        summary += " " + notice
    elif req.purpose == "book":
        # 적지 않은 시간은 다음 제안에서 빈 시간으로 보인다. 사용자가 알고 있어야 한다.
        summary += " Iris 일정에는 적지 않았으니 다른 약속을 잡을 때 확인해 주세요."
    else:
        summary += " 캘린더 일정은 바꾸지 않았어요."
    return BookingResult(
        outcome="CONFIRMED",
        confirmed_start=start,
        confirmed_end=end,
        calendar=calendar,
        summary=summary,
    )


def _alternative(report: CallEvidence) -> BookingResult:
    return BookingResult(
        outcome="ALTERNATIVE",
        alternatives=report.alternatives,
        summary="다른 시간을 제안받았어요." + _options(report),
    )


def unreached(report: CallEvidence) -> bool:
    """상대와 말하지 못하고 끝난 전화인가. 답을 듣지 못했는데 예약이 그대로라고 아는 경우는 이것뿐이다."""
    return report.report == "final" and report.effect == "unchanged" and report.answer == "unknown"


def never_spoke(step: ApprovedStep) -> bool:
    """예약처와 한 번도 말하지 않았다고 확인된 실행인가. 걸지 않았거나, 걸었지만 연결되지 않았다.

    이런 전화로는 예약이 바뀔 수 없다. 앞서 통화한 실행의 추가 발신은 해당하지 않는다.
    """
    report = step.phone.evidence
    earlier = getattr(step, "history", ())
    return bool(
        report
        and (report.dispatch == "not_sent" or unreached(report))
        and not any(previous.phone.entered_at for previous in earlier)
    )


def _missed(req: CallRequirements) -> BookingResult:
    if req.mode == "inquire_only":
        undone = "가능한 시간을 묻지 못했어요."
    elif req.purpose == "reschedule":
        undone = "예약을 옮기지 못했어요."
    else:
        undone = "예약하지 못했어요."
    return BookingResult(
        outcome="UNKNOWN",
        summary=(
            f"상대가 전화를 받지 않았거나 통화 중이어서 {undone} "
            "자동으로 다시 걸지 않으니 필요하면 직접 연락해 주세요."
        ),
    )


def _not_dialed(execution: ExecutionState) -> bool:
    phone = execution.phone
    return (
        not phone.entered_at
        or phone.dispatch == "not_sent"
        or (phone.evidence is not None and phone.evidence.dispatch == "not_sent")
    )


def _booking(state: CheckRef, inputs: "CheckInputs | None") -> BookingResult | None:
    execution = state.execution
    if not execution:
        return None
    phone = execution.phone
    report = phone.evidence
    unknown = BookingResult(outcome="UNKNOWN", summary="예약 처리 결과를 확인하지 못했어요.")
    try:
        execution.check_step()
        phone.check_step()
        if (
            execution.grant.owner != state.scope
            or execution.grant.run_id != state.run_id
            or execution.grant.task_id != state.task_id
            or execution.candidate.proposal_id != state.proposal_id
            or (phone.entered_at and phone.entered_at < execution.decision.decided_at)
            or (
                report
                and phone.dispatch in ("sent", "not_sent")
                and report.dispatch != phone.dispatch
            )
        ):
            raise ValueError("다른 실행의 근거입니다.")
        if report:
            report.check_report()
        if inputs and phone.entered_at:
            from .check_execution import resolve_action_ref

            resolve_action_ref(execution, inputs)
        if _not_dialed(execution):
            candidate = execution.candidate
            for earlier in reversed(execution.history):
                earlier.check_step()
                earlier.phone.check_step()
                earlier.check_followup(candidate)
                candidate = earlier.candidate
                if earlier.phone.entered_at:
                    old = earlier.phone.evidence
                    if not old or old.answer != "alternatives":
                        return unknown
                    old.check_report()
                    return _alternative(old)
            return None
    except ValueError:
        return unknown
    if not report or report.report != "final":
        return unknown
    if report.effect in ("booked", "rescheduled"):
        return _change(execution, report)
    if unreached(report):
        return _missed(execution.grant.phone.requirements)
    if report.target_match == "different":
        return unknown
    if report.answer == "declined":
        return BookingResult(outcome="DECLINED", summary="예약처가 요청을 거절했어요.")
    if report.answer == "needs_user":
        # 구버전 종료 행은 당시 안내로만 재검증한다. 임의의 저장 문구를 신뢰하지 않는다.
        summary = "예약을 진행하려면 추가 확인이 필요해요."
        if not (
            isinstance(state, ClosedCheck)
            and state.booking_result
            and state.booking_result.summary in (summary, "실행을 중단했어요. " + summary)
        ):
            summary += " 예약처에 필요한 정보와 현재 예약 상태를 직접 확인해 주세요."
        return BookingResult(outcome="NEEDS_USER", summary=summary)
    if execution.grant.phone.requirements.mode == "inquire_only" and report.answer in (
        "answered",
        "alternatives",
    ):
        return BookingResult(
            outcome="ANSWERED",
            alternatives=report.alternatives,
            summary=(
                "가능한 시간만 문의했어요." + _options(report)
                if report.alternatives
                else "예약처에서 답변을 받았지만 가능한 시각은 확인되지 않았어요."
            ),
        )
    if report.answer == "alternatives" and report.alternatives:
        return _alternative(report)
    return unknown


def _as_saved(state: CheckRef, message: str) -> str:
    """문구를 고치기 전에 끝난 실행에는 그때 저장한 문구를 쓴다. 다른 문구는 인정하지 않는다."""
    if isinstance(state, ClosedCheck) and state.result:
        # 문구를 고친 시점이 서로 달라, 저장한 문장에는 이전 문구가 일부만 남아 있을 수 있다.
        known = {message}
        for current, before in _REWORDED:
            known |= {said.replace(current, before) for said in known}
        if state.result.message in known:
            return state.result.message
    return message


def _review(
    state: CheckRef,
    booking: BookingResult | None,
    *,
    can_repair: bool = False,
    waiting: bool = False,
    check_unknown: bool = False,
) -> CompletionReview:
    execution = state.execution
    outcome = booking.outcome if booking else None
    return review_grant(
        execution.grant if execution else None,
        version=state.version,
        confirmed=outcome == "CONFIRMED",
        answered=outcome == "ANSWERED",
        phone_unknown=outcome == "UNKNOWN" or (not execution and check_unknown),
        calendar=booking.calendar
        if booking and execution and execution.calendar
        else "not_requested",
        can_repair=bool(
            can_repair
            and execution
            and not (
                execution.finished
                or execution.blocked
                or execution.cancelled
                or execution.calendar
                or execution.repair_entered
            )
        ),
        waiting=waiting,
    )


def left_undone(closed: ClosedCheck) -> bool:
    """예약처와 말하지 못했다고 확인된 채 끝나, 다음 알림에서 같은 일을 다시 도와도 되는가.

    사용자가 거절하거나 중지한 일, 이미 해결된 일, 처리할 방법이 없다고 확인한 일은 다시 알리지 않는다.
    """
    if closed.execution and closed.execution.cancelled:
        return False
    # 전화했거나, 했는지 모르면 예약 결과가 있다. 그 가운데 연결되지 않은 전화만 하지 않은 것과 같다.
    if closed.booking_result and not never_spoke(closed.execution):
        return False
    if closed.reason is None:
        return closed.status != TaskStatus.CANCELLED
    return closed.reason not in ("rejected", "resolved", "unsupported", "call_unsupported")


def review_check(
    state: CheckRef,
    *,
    inputs: "CheckInputs | None" = None,
    can_repair: bool = False,
    waiting: bool = False,
) -> CompletionReview:
    """종료 제안 시점에만 보완 기회를 판단한다. 외부 작업은 새로 요청하지 않는다."""
    return _review(state, _booking(state, inputs), can_repair=can_repair, waiting=waiting)


def project_result(
    state: CheckRef,
    status: TaskStatus,
    reason: CheckReason | None = None,
    *,
    inputs: "CheckInputs | None" = None,
) -> Projection:
    """저장할 종료 판정 한 건을 만든다. 모델 문장과 도구 호출 상태는 공개하지 않는다."""
    execution = state.execution
    booking = _booking(state, inputs)
    check_failed = reason in ("unverified", "error") or reason in get_args(CheckFailure)
    review = _review(
        state,
        booking,
        check_unknown=check_failed or (reason is None and status == TaskStatus.FAILED),
    )
    cancelled = reason is None and (
        status == TaskStatus.CANCELLED or bool(execution and execution.cancelled)
    )
    if booking:
        if booking.outcome in ("CONFIRMED", "ANSWERED") and not review.unmet:
            status = TaskStatus.COMPLETED
        elif booking.outcome in ("CONFIRMED", "ALTERNATIVE", "NEEDS_USER"):
            status = TaskStatus.PARTIAL_FAILED
        else:
            status = TaskStatus.FAILED
        message = booking.summary
        if cancelled:
            status = TaskStatus.CANCELLED
            message = "실행을 중단했어요. " + message
        elif booking.outcome == "ALTERNATIVE":
            message += {
                "rejected": " 추가 전화 요청을 거절해 다시 전화하지 않았어요.",
                "expired": " 승인 기한이 지나 다시 전화하지 않았어요.",
                "display": " 승인 조건을 표시할 수 없어 다시 전화하지 않았어요.",
                "stale": " 조건이 달라져 다시 전화하지 않았어요.",
                "followup_revoked": " 다시 전화하지 않았어요. " + ACCESS_GUIDANCE,
            }.get(reason, " 다시 전화하지 않았어요." if _not_dialed(execution) else "")
    else:
        if reason in ("resolved", "unsupported", "call_unsupported"):
            status = TaskStatus.COMPLETED
        elif cancelled or reason in ("expired", "rejected"):
            status = TaskStatus.CANCELLED
        elif execution or check_failed:
            status = TaskStatus.FAILED
        message = check_message(status, reason)
        if reason == "unsupported":
            message = "이 조건으로 처리할 방법이 없어 전화하거나 일정을 바꾸지 않았어요."
        elif execution and reason in (None, "error"):
            evidence = execution.phone.evidence
            cause = {
                "expired": "발신 기한이 지났어요.",
                "target_changed": "전화할 대상이 달라졌어요.",
                # KAT나 일정을 잠시 읽지 못한 경우도 여기로 온다. 계속 불가능한 것처럼 말하지 않는다.
                "unsupported": "지금은 전화를 걸 수 없어요.",
                "denied": "발신이 허용되지 않았어요.",
                "stopped": "발신 전에 중단했어요.",
            }.get(evidence.reason if evidence else None, "발신 조건을 확인할 수 없었어요.")
            message = (
                "실행을 중단했어요." if cancelled else cause
            ) + " 전화하거나 일정을 바꾸지 않았어요."
    message = _as_saved(state, message)
    if booking:
        booking = booking.model_copy(update={"summary": message})
    return Projection(
        result=TaskResult(task_id=state.task_id, status=status, message=message),
        booking=booking,
        preview=RunPreviews.check_result(status, message),
        # 새 예약도 확정되면 마감까지 할 일이 끝난다. 남겨 두면 같은 예약을 또 전화할 수 있다.
        resolve=reason == "resolved" or bool(booking and booking.outcome == "CONFIRMED"),
        missing=review.unmet,
    )
