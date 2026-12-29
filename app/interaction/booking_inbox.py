"""인증한 소유자의 제안과 예약 확인 실행을 같은 승인 규칙으로 보여 준다."""

from datetime import datetime
from uuid import UUID, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from psycopg import Error as DatabaseError
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import (
    BookingApprovalView,
    BookingDecision,
    Clarification,
    ClarificationAnswer,
    ProposalCheck,
    Scope,
)
from app.contracts.inbox import Button, Card, Command, ContactRequest
from app.contracts.operations import ResourceReadError
from app.runtime import router as runtime
from app.runtime.checks import booking_objective
from app.runtime.clarification import public_check_question
from app.runtime.runs import Run

from . import booking

_SEOUL = ZoneInfo("Asia/Seoul")
_CHECKED = "계정과 예약 정보를 확인했어요"


def _time(value: datetime) -> str:
    return value.astimezone(_SEOUL).strftime("%Y-%m-%d %H:%M:%S")


def _id(scope: Scope, source: UUID, stage: str) -> UUID:
    return uuid5(source, f"booking:{scope.model_dump_json()}:{stage}")


def _stale() -> HTTPException:
    return HTTPException(409, "제안이나 승인 조건이 바뀌었어요. 다시 확인해 주세요.")


async def _offers(request: Request) -> list[booking.ProposalView]:
    try:
        offers = await booking.proposals(request, request.state.booking)
    except (ResourceReadError, SQLAlchemyError, DatabaseError, TimeoutError):
        raise HTTPException(503, "예약 제안을 확인하지 못했어요.") from None
    if not offers:
        return offers
    # 접수 저장과 제안 보류 사이에도 같은 요청의 실행 버튼을 다시 열지 않는다.
    started = {run.check.proposal_id for run in _active(request)}
    return [item for item in offers if item.proposal_id not in started]


def _offer(scope: Scope, proposal: booking.ProposalView, ready: bool) -> Card:
    actions = []
    contact = None
    if not ready:
        hint = "지금은 전화 문의를 사용할 수 없어요. 예약처에 직접 문의해 주세요."
    elif needed := proposal.inquiry_needed:
        hint = "문의처와 희망 시간을 먼저 등록해 주세요. 전화는 따로 승인해야 해요."
        contact = ContactRequest(proposal_id=proposal.proposal_id, **needed.model_dump())
    else:
        hint = "먼저 일정과 문의 조건만 확인해요. 전화는 따로 승인해야 해요."
        actions.append(Button(action="booking_check", label="문의 조건 확인", style="primary"))
    return Card(
        id=_id(scope, proposal.proposal_id, "offer"),
        reference_id=proposal.proposal_id,
        kind="booking",
        title="일정이 겹쳐요" if proposal.kind == "schedule_conflict" else "마감이 다가와요",
        message=proposal.message,
        details=[f"확인 기한(한국 시간): {_time(proposal.expires_at)}", hint],
        actions=actions,
        inquiry_needed=contact,
    )


def _approval_id(scope: Scope, view: BookingApprovalView) -> UUID:
    item = view.approval
    return _id(scope, item.approval_id, f"decision:{item.run_id}:{view.view_version}")


def _confirmable(view: BookingApprovalView) -> bool:
    return (
        "confirm_within_limits" in view.allowed_options
        and view.confirm_before is not None
        and not view.approval.disclosure_fields
        and (
            view.approval.calendar_effect == "none"
            or (view.approval.calendar_effect == "update" and view.calendar_before is not None)
        )
    )


def _approval(request: Request, view: BookingApprovalView) -> Card:
    item = view.approval
    inquire = "inquire_only" in view.allowed_options
    confirm = _confirmable(view)
    move = confirm and item.calendar_effect == "update"
    details = [f"문의처: {item.destination}"]
    if getattr(request.app.state, "journey_lab", None):
        details.append("모의 전화예요. 실제 번호로 연결되지 않아요.")
    if view.duration_minutes:
        details.append(f"예약 소요 시간: {view.duration_minutes}분")
    details.append("문의할 시간대(한국 시간)")
    details.extend(f"{_time(w.start)} ~ {_time(w.end)}" for w in item.allowed_windows)
    details.extend(
        [
            "전화 1회 · 이름과 생년월일은 전달하지 않아요. 시간만 문의하면 일정도 바뀌지 않아요."
            if move
            else "전화 1회 · 이름과 생년월일은 전달하지 않으며 캘린더는 변경하지 않아요."
            if confirm
            else "전화 1회 · 개인정보 전달, 예약 확정·변경·취소 및 일정 변경 금지",
            f"승인 기한: {_time(item.expires_at)} · 발신 마감: {_time(view.dial_before)}",
        ]
    )
    actions = []
    objective = item.objective
    if inquire:
        if len(view.allowed_options) > 1 and not confirm:
            objective = booking_objective(
                ("inquire_only",), reschedule=False, duration=None, calendar=False
            )
        actions.append(
            Button(action="booking_inquire_only", label="시간만 전화 문의", style="primary")
        )
    if confirm and view.confirm_before:
        details.append(f"전화로 확정할 수 있는 기한: {_time(view.confirm_before)}")
        if move and view.calendar_before:
            details.append(
                f"변경 확정 시 기존 일정 한 건만 이동 · 마감: {_time(view.calendar_before)}"
            )
        actions.append(
            Button(
                action="booking_confirm_within_limits",
                label="전화로 변경 확정 후 기존 일정 이동" if move else "전화해서 확정",
            )
        )
    actions.append(Button(action="booking_decline", label="거절", style="danger"))
    return Card(
        id=_approval_id(request.state.scope, view),
        reference_id=item.approval_id,
        kind="booking",
        title="어디까지 전화로 진행할까요?"
        if confirm
        else "전화 문의를 승인할까요?"
        if inquire
        else "시간만 문의할 수 없는 조건이에요",
        message=objective
        if inquire or confirm
        else "이 화면에서는 예약을 확정하거나 변경할 수 없어요.",
        details=details,
        actions=actions,
    )


def _answers(question: Clarification) -> dict[str, tuple[str, ClarificationAnswer]]:
    if question.preview.kind == "text":
        answer = ClarificationAnswer(question_id=question.question_id, text=_CHECKED)
        return {"booking_checked": (_CHECKED, answer)}
    return {
        f"booking_choice_{i}": (
            option.label,
            ClarificationAnswer(question_id=question.question_id, option_id=option.id),
        )
        for i, option in enumerate(question.preview.options)
    }


def _question(scope: Scope, question: Clarification) -> Card:
    return Card(
        id=_id(scope, question.question_id, "answer"),
        kind="booking",
        title="확인할 정보가 있어요",
        message=question.preview.title,
        details=[
            "답변은 전화 승인이 아니에요.",
            f"답변 기한(한국 시간): {_time(question.expires_at)}",
        ],
        actions=[Button(action=key, label=label) for key, (label, _) in _answers(question).items()]
        + [Button(action="booking_stop", label="확인 중단")],
    )


def _active(request: Request) -> list[Run]:
    checks, scope = request.state.checks, request.state.scope
    return [
        run
        for run in checks.runs.values()
        if run.checks is checks
        and run.check
        and run.check.scope == run.task.scope == scope
        and not run.expired
        and run.id not in checks.ledger.quarantined
    ]


async def _progress(request: Request) -> dict[UUID, Card]:
    scope = request.state.scope
    try:
        pending = await runtime.pending(request, v2=True)
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        # 결정이나 종료 저장 중에는 승인 일부만 보여 주거나 다시 제출시키지 않는다.
        request.state.inbox_poll = True
        pending_id = _id(scope, scope.user_id, "pending")
        return {
            pending_id: Card(
                id=pending_id,
                kind="booking",
                title="문의 상태 확인 중",
                message="승인 대기를 확인하지 못했어요. 잠시 후 다시 확인할게요.",
            )
        }
    current = {view.approval.run_id: _approval(request, view) for view in pending}
    for run in _active(request):
        if run.id in current:
            continue
        try:
            saved = await runtime.get_run(request, run.id)
            view = await runtime.get_status(saved, v2=True)
        except HTTPException as exc:
            if exc.status_code == 404:
                continue
            if exc.status_code != 503:
                raise
            view = None
        if view and view.clarification:
            current[run.id] = _question(scope, view.clarification)
        elif view and view.booking_state and view.booking_state.current:
            current[run.id] = _approval(request, view.booking_state.current)
        else:
            request.state.inbox_poll = True
            current[run.id] = Card(
                id=_id(scope, run.id, "progress"),
                kind="booking",
                title="문의 상태 확인 중",
                message=(view and view.message) or "아직 확인된 결과가 없어요.",
            )
    return current


async def cards(request: Request) -> list[Card]:
    service, scope = request.state.booking, request.state.scope
    current = await _progress(request)
    for closed in await runtime.completed_checks(request):
        details = []
        if closed.execution:
            item = closed.execution.candidate.view.approval
            details.append(f"문의처: {item.destination}")
            if closed.execution.decision.decision.option_id == "inquire_only":
                details.append("시간만 문의한 요청이에요. 예약 확정과 일정 변경은 별도예요.")
        if (
            closed.recheck
            and not closed.recheck.stopped
            and request.state.checks.providers.now() < closed.recheck.until
        ):
            request.state.inbox_poll = True
            details.append("새로 전화하지 않고 기존 요청의 결과를 다시 확인하고 있어요.")
        current[closed.run_id] = Card(
            id=_id(scope, closed.run_id, f"result:{closed.result_version}"),
            reference_id=closed.run_id,
            kind="booking",
            title="예약 문의 결과",
            message=closed.result.message,
            details=details,
        )
    result = list(current.values())
    offers = await _offers(request)
    if offers:
        ready = service.inquiry_ready
        result.extend(_offer(scope, item, ready) for item in offers)
    return result


async def _respond(request: Request, command: Command) -> None:
    scope, target, action = request.state.scope, command.target_id, command.action
    for run in _active(request):
        if not run.waiting:
            continue
        if run.approval and run.check.candidate:
            view = run.check.candidate.view
            if target != _approval_id(scope, view):
                continue
            if action == "booking_inquire_only" and "inquire_only" in view.allowed_options:
                option = "inquire_only"
            elif action == "booking_confirm_within_limits" and _confirmable(view):
                option = "confirm_within_limits"
            elif action == "booking_decline":
                option = None
            else:
                raise _stale()
            decision = BookingDecision(
                approval_id=view.approval.approval_id,
                approve=option is not None,
                option_id=option,
            )
            # 거절에는 외부 재조회를 요구하지 않는다. 승인 시 Runtime이 원본까지 대조한다.
            owned = await runtime.decision_run(request, run.id)
            if owned is not run:
                raise _stale()
            await runtime.decide_run(decision, owned, v2=True)
            return
        question = public_check_question(run.pending_question)
        if not question or target != _id(scope, question.question_id, "answer"):
            continue
        owned = await runtime.get_run(request, run.id)
        if owned is not run or public_check_question(run.pending_question) != question:
            raise _stale()
        if action == "booking_stop":
            await runtime.cancel_run(run, v2=True)
        elif answer := _answers(question).get(action):
            await runtime.answer_run(answer[1], run, v2=True)
        else:
            raise _stale()
        return
    raise _stale()


async def act(request: Request, command: Command) -> None:
    scope, checks = request.state.scope, request.state.checks
    if command.action == "booking_check":
        if not request.state.booking.inquiry_ready:
            raise _stale()
        for item in await _offers(request):
            if command.target_id == _id(scope, item.proposal_id, "offer"):
                if item.inquiry_needed:
                    raise _stale()
                await runtime.check_proposal(
                    item.proposal_id, ProposalCheck(request_id=command.request_id), request, v2=True
                )
                break
        else:
            raise _stale()
    else:
        await _respond(request, command)
    checks.storage.refresh_widgets(scope)
