"""제안 확인 중 수집한 근거를 대조한다. 승인 후보는 실행 권한이 아니다."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, Self
from uuid import UUID
from weakref import WeakKeyDictionary

from pydantic import AwareDatetime, Field, model_validator

from app.contracts import (
    Approval,
    BookingApproval,
    BookingApprovalView,
    CalendarSnapshot,
    Scope,
    TimeWindow,
)
from app.contracts._base import Contract
from app.contracts.booking import (
    AccountChoice,
    ApprovedCall,
    CallRequirements,
    CallSupport,
    DisclosurePermission,
    DisclosureRef,
    TargetCandidate,
)
from app.contracts.notification import Option
from app.contracts.operations import RecheckPolicy, ResourceReadError
from app.contracts.proactivity import ProposalEvidence

from .check_selection import CheckSelection as CheckSelection

READ_TIMEOUT_SECONDS = 5
# 실행 자리 8개에서 대상·일정을 각각 읽을 수 있다. 취소가 끝나지 않은 읽기도 포함한다.
MAX_PREAPPROVAL_READS = 16
_preapproval_reads: WeakKeyDictionary[asyncio.AbstractEventLoop, set[asyncio.Future]] = (
    WeakKeyDictionary()
)
_cancelled_reads: set[asyncio.Future] = set()


class ProposalNotRegistered(ResourceReadError):
    """새 요청에는 404로 응답하지만 재기동한 실행의 원본 소실을 뜻하지 않는다."""

    def __init__(self):
        super().__init__("not_found")


def read_deadline() -> float:
    """목록이나 복원에서 대기 건수만큼 조회 제한 시간이 늘지 않도록 공유한다."""
    return asyncio.get_running_loop().time() + READ_TIMEOUT_SECONDS


@asynccontextmanager
async def limit_reads(
    now: Callable[[], datetime], expires_at: datetime, *, read_by: float | None = None
) -> AsyncIterator[None]:
    """원본을 읽는 동안만 제한한다. 저장·발신·일정 쓰기의 응답은 취소하지 않는다."""
    loop = asyncio.get_running_loop()
    until = min(read_deadline(), loop.time() + (expires_at - now()).total_seconds())
    if read_by is not None:
        until = min(until, read_by)
    if until <= loop.time():
        raise ResourceReadError("unavailable")
    try:
        async with asyncio.timeout_at(until):
            yield
    except Exception as exc:
        # 취소를 조건 변경 등으로 변환한 늦은 응답으로 기존 승인을 폐기하지 않는다.
        if isinstance(exc, TimeoutError) or loop.time() >= until or now() >= expires_at:
            raise ResourceReadError("unavailable") from None
        raise
    if loop.time() >= until or now() >= expires_at:
        raise ResourceReadError("unavailable")


def _discard_read(task: asyncio.Future) -> None:
    _cancelled_reads.discard(task)
    if not task.cancelled():
        task.exception()


async def read_with_limit[T](
    now: Callable[[], datetime],
    expires_at: datetime,
    read: Callable[[], Awaitable[T]],
    *,
    read_by: float | None = None,
    preapproval: bool = False,
) -> T:
    """순수 조회만 분리한다. 제공자가 취소를 늦게 처리해도 호출자는 기한에 복귀한다."""
    async with limit_reads(now, expires_at, read_by=read_by):
        # 확인용 조회가 밀려도 승인 재검사와 이미 시작한 작업의 원본 대조는 계속한다.
        if preapproval:
            pending = _preapproval_reads.setdefault(asyncio.get_running_loop(), set())
            if len(pending) >= MAX_PREAPPROVAL_READS:
                raise ResourceReadError("unavailable")
        task = asyncio.ensure_future(read())
        if preapproval:
            pending.add(task)
            task.add_done_callback(pending.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # 저장이나 공개는 호출자만 수행한다. 뒤늦은 응답은 예외까지 회수하고 버린다.
            _cancelled_reads.add(task)
            task.add_done_callback(_discard_read)
            task.cancel()
            raise


def valid_basis(basis: ProposalEvidence, now: datetime) -> bool:
    """접수 뒤에는 같은 제안의 보류와 유효 기간을 확인한다. 새로 접수하지 않는다."""
    if basis.hold_state != "accepted":
        return basis.can_start(now)
    return (
        basis.state == "active"
        and basis.source is not None
        and basis.history_complete_since is not None
        and basis.history_complete_until is not None
        and basis.history_complete_since <= basis.problem_started_at <= basis.source.occurred_at
        and basis.source.occurred_at <= now
        and now
        < min(basis.history_complete_until, basis.proposal.expires_at, basis.reference_until)
    )


class CheckLimits(Contract, frozen=True):
    """서버가 조회를 허용한 구간과 조건. 모델 입력이나 기존 승인안에서 읽지 않는다."""

    purpose: Literal["reschedule", "book"]
    windows: tuple[TimeWindow, ...] = Field(min_length=1)
    disclosures: tuple[DisclosureRef, ...]
    dial_before: AwareDatetime
    confirm_before: AwareDatetime
    calendar_before: AwareDatetime | None = None
    synced_since: AwareDatetime
    original_period: TimeWindow | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if (self.original_period is not None) != (self.purpose == "reschedule"):
            raise ValueError("기존 예약을 변경할 때만 원래 일정 조회 구간이 필요합니다.")
        if self.dial_before > self.confirm_before or (
            self.calendar_before is not None
            and (self.purpose != "reschedule" or self.calendar_before < self.confirm_before)
        ):
            raise ValueError("허용한 작업과 기한이 맞지 않습니다.")
        return self


class CheckContext(Contract, frozen=True):
    run_id: UUID
    task_id: UUID
    owner: Scope
    account: AccountChoice
    basis: ProposalEvidence
    limits: CheckLimits

    @property
    def selected(self) -> Scope:
        return self.owner.model_copy(update={"account_id": self.account.account_id})

    def check_period(self, data: CalendarSnapshot, period: TimeWindow, now: datetime) -> None:
        if not (
            data.account_id == self.account.account_id
            and self.limits.synced_since <= data.synced_at <= now
            and data.period.start <= period.start < period.end <= data.period.end
        ):
            raise ValueError("일정 조회 범위나 동기화 시각을 확인할 수 없습니다.")

    def check_target(self, target: TargetCandidate, now: datetime) -> None:
        """충돌을 일으킨 일정과 변경할 예약을 구별한다. 일정 수정 버전은 예약 키와 별개다."""
        conflict, source = self.basis.conflict, self.basis.source
        event = target.event
        if (
            not source
            or self.owner.account_id not in (None, self.account.account_id)
            or target.relation not in ("first", "same")
            or target.refs.account_id not in (None, self.account.account_id)
        ):
            raise ValueError("예약 대상을 다시 확인해야 합니다.")
        if self.limits.purpose == "book":
            if (
                conflict
                or event
                or target.refs.target_ref
                or target.refs.booking_ref
                or target.refs.event_id
            ):
                raise ValueError("신규 예약과 기존 예약의 근거가 섞였습니다.")
            return
        if (
            not target.refs.target_ref
            or not event
            or not conflict
            or not self.limits.original_period
            or event.window.start < self.limits.original_period.start
            or event.window.end > self.limits.original_period.end
            or target.refs.account_id != conflict.account_id
            or event.event_id == conflict.event_id
            or event.window.start != source.facts.starts_at
            or event.window.start <= now
        ):
            raise ValueError("기존 예약과 충돌 일정을 구별할 수 없습니다.")

    def check_conflict(
        self, target: TargetCandidate, data: CalendarSnapshot, now: datetime
    ) -> None:
        conflict, event = self.basis.conflict, target.event
        if not conflict or not event:
            raise ValueError("충돌 일정이 없습니다.")
        self.check_period(data, event.window, now)
        original = [item for item in data.events if item.event_id == event.event_id]
        others = [item for item in data.events if item.event_id == conflict.event_id]
        if (
            original != [event]
            or len(others) != 1
            or others[0].revision != conflict.revision
            or not overlaps(others[0].window, event.window)
        ):
            raise ValueError("원래 예약과 충돌을 확인할 수 없습니다.")

    def call_for(self, target: TargetCandidate, option: Option) -> ApprovedCall:
        """대상·길이와 정보 제공 범위를 선택별로 고정한다. 문의에는 예약 식별자도 없다."""
        confirm = option == "confirm_within_limits"
        limits, refs = self.limits, target.refs
        disclosures = limits.disclosures if confirm else ()
        duration = target.duration if confirm else None
        req = CallRequirements(
            branch_ref=refs.branch_ref,
            contact_ref=refs.contact_ref,
            service_ref=refs.service_ref,
            purpose=limits.purpose if confirm else "availability",
            mode=option,
            target_ref=refs.target_ref if confirm else None,
            windows=limits.windows,
            duration_minutes=duration.minutes
            if duration and duration.applies_to_new_slot
            else None,
            disclosure_fields=tuple(item.field for item in disclosures),
            dial_before=limits.dial_before,
            confirm_before=limits.confirm_before if confirm else None,
        )
        return ApprovedCall(requirements=req, disclosures=disclosures)


def overlaps(left: TimeWindow, right: TimeWindow) -> bool:
    return left.start < right.end and right.start < left.end


class TargetEvidence(Contract, frozen=True):
    context: CheckContext
    synced_at: AwareDatetime | None
    target: TargetCandidate
    valid_until: AwareDatetime
    # 지원 여부는 실제로 조회한 요청과 한 쌍으로 유지한다.
    assessed: tuple[tuple[ApprovedCall, CallSupport], ...]


def booking_objective(
    options: tuple[Option, ...], *, reschedule: bool, duration: int | None, calendar: bool
) -> str:
    """승인 문구는 선택별로 지킬 수 있는 동작에서만 만든다."""
    if "confirm_within_limits" not in options:
        return "한 번 전화해 가능한 시간만 묻습니다. 개인정보를 제공하거나 예약과 일정을 변경하지 않습니다."
    action = "예약 변경" if reschedule else "신규 예약"
    # 길이를 모르면 시작만 대조할 수 있다. 예약 전체가 허용 시간에 든다고 약속하지 않는다.
    period = f"{duration}분 전체가 허용 시간 안에 들면" if duration else "허용 시간 안에 시작하는"
    text = [f"한 번 전화해 {period} {action} 한 건을 바로 확정합니다."]
    if not duration:
        text.append("상대가 끝나는 시각을 말하면 그 시각도 허용 시간 안이어야 합니다.")
    if reschedule:
        text.append("어떤 예약인지 확인하려고 상대에게 기존 예약 시각을 알립니다.")
        text.append(
            "변경이 확인되면 기존 일정 한 건도 옮깁니다."
            if calendar
            else "캘린더 일정은 바꾸지 않습니다."
        )
    if "inquire_only" in options:
        text.append(
            "문의만 선택하면 한 번 전화해 시간만 묻고 "
            "개인정보를 제공하거나 예약과 일정을 변경하지 않습니다."
        )
    return " ".join(text)


class ApprovalCandidate(Contract, frozen=True):
    context: CheckContext
    target: TargetCandidate
    calls: tuple[ApprovedCall, ...] = Field(min_length=1)
    rechecks: tuple[RecheckPolicy, ...] = ()
    expires_at: AwareDatetime
    operation_id: UUID | None = None

    @property
    def objective(self) -> str:
        last = self.calls[-1].requirements
        return booking_objective(
            tuple(call.requirements.mode for call in self.calls),
            reschedule=last.purpose == "reschedule",
            duration=last.duration_minutes,
            calendar=self.context.limits.calendar_before is not None,
        )

    def render(self, approval: Approval, view_version: int) -> BookingApprovalView:
        """그래프가 발급한 승인 ID를 사용한다. 새 승인이나 후속 작업을 만들지 않는다."""
        req = self.calls[-1].requirements
        action = approval.action
        if (
            approval.status != "pending"
            or action.operation_id != self.operation_id
            or action.task_id != self.context.task_id
            or action.scope != self.context.owner
            or action.tool_name != "propose_booking"
            or action.arguments
            not in (
                {"option": req.mode},
                {"candidate_id": str(action.operation_id)},
            )
        ):
            raise ValueError("이 제안과 연결된 승인 대기가 아닙니다.")
        return self.view_for(approval.approval_id, approval.expires_at, view_version)

    def view_for(
        self, approval_id: UUID, expires_at: datetime, view_version: int
    ) -> BookingApprovalView:
        """기존 승인 시각과 ID를 유지한 채 검증한 조건에서 표시 내용을 다시 만든다."""
        req = self.calls[-1].requirements
        calendar = (
            self.context.limits.calendar_before if req.mode == "confirm_within_limits" else None
        )
        view = BookingApprovalView(
            approval=BookingApproval(
                run_id=self.context.run_id,
                approval_id=approval_id,
                expires_at=min(self.expires_at, expires_at),
                destination=self.target.destination,
                objective=self.objective,
                allowed_windows=req.windows,
                disclosure_fields=req.disclosure_fields,
                calendar_effect="update" if calendar else "none",
            ),
            allowed_options=tuple(c.requirements.mode for c in self.calls),
            reason="initial",
            view_version=view_version,
            duration_minutes=req.duration_minutes,
            dial_before=req.dial_before,
            confirm_before=req.confirm_before,
            calendar_before=calendar,
        )
        if not all(
            c == self.context.call_for(self.target, c.requirements.mode)
            and self.target.matches_call(c.requirements)
            and c.matches_view(view)
            for c in self.calls
        ):
            raise ValueError("조회한 통화 조건과 표시할 선택지가 다릅니다.")
        return view


def validate_candidate(
    evidence: TargetEvidence,
    permissions: tuple[DisclosurePermission, ...],
    requested: Option,
    now: datetime,
) -> ApprovalCandidate:
    """전화 선택별 근거를 대조한다. 실제 제안 전에는 후보 시간의 조회 결과도 필요하다."""
    context = evidence.context
    target, limits = evidence.target, context.limits
    deadlines = [
        context.basis.proposal.expires_at,
        context.basis.reference_until,
        limits.dial_before,
        evidence.valid_until,
    ]
    context.check_target(target, now)
    if not valid_basis(context.basis, now):
        raise ValueError("제안 근거가 만료됐습니다.")
    deadlines.append(context.basis.history_complete_until)
    deadlines.extend(w.start for w in limits.windows)
    if target.event:
        deadlines.append(target.event.window.start)
    if now >= min(deadlines):
        raise ValueError("조회한 근거나 요청한 시간의 기한이 지났습니다.")
    calls = []
    rechecks = []
    for call, support in evidence.assessed:
        req = call.requirements
        confirm = req.mode == "confirm_within_limits"
        if confirm and requested == "inquire_only":
            continue
        if call != context.call_for(target, req.mode):
            raise ValueError("지원 여부를 확인한 조건이 다릅니다.")
        if not target.matches_call(req) or not support.allows(req, now):
            continue
        if not support.recheck or support.recheck.available_until <= (
            req.confirm_before or req.dial_before
        ):
            continue
        if confirm:
            if req.purpose == "reschedule" and req.duration_minutes is None:
                continue
            if not call.permits_disclosure(context.owner, permissions, now):
                continue
            if limits.calendar_before:
                calendar = target.calendar_support
                if (
                    not calendar
                    or not calendar.can_update(now)
                    or calendar.recheck.available_until <= limits.calendar_before
                    or not {"start", "end"}
                    <= set(context.account.writable_fields) & set(target.writable_fields)
                ):
                    continue
            deadlines.extend(p.valid_until for p in permissions)
        calls.append(call)
        rechecks.append(support.recheck)
        deadlines.append(support.valid_until)
    if not calls:
        raise ValueError("이 조건으로 제안할 수 있는 통화 방식이 없습니다.")
    return ApprovalCandidate(
        context=context,
        target=target,
        calls=tuple(calls),
        rechecks=tuple(rechecks),
        expires_at=min(deadlines),
    )
