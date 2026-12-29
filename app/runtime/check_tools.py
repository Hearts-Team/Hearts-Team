"""한 실행의 허용된 조회와 제안만 기존 Agent Loop에 주입한다."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from langchain_core.tools import InjectedToolArg, tool
from langgraph.prebuilt import ToolRuntime

from app.contracts import (
    Action,
    ApprovalField,
    ApprovalPreview,
    Task,
    TimeWindow,
    ToolOutcome,
    ToolResult,
)
from app.contracts.booking import DisclosurePermission, TargetInspection, TargetQuery, TargetRefs
from app.contracts.interfaces import (
    ActionConflict,
    Arguments,
    BookingCalendar,
    BookingPhone,
    BookingResources,
    ProposalSupport,
    ToolSpec,
)
from app.contracts.notification import Option
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalEvidence, StaleProblem
from app.core.config import APPROVAL_TTL

from .check_approval import target_digest
from .check_selection import EventChoice, basis_digest
from .check_state import RevokedProblem, identify_target, needs_detailed_terms
from .checks import (
    ApprovalCandidate,
    CheckContext,
    CheckLimits,
    CheckSelection,
    TargetEvidence,
    overlaps,
    read_deadline,
    read_with_limit,
    valid_basis,
    validate_candidate,
)
from .completion import review_completion
from .state import CheckFailure, CheckIssue, ReviewState
from .trace import RunTrace


def read_issue(exc: Exception) -> CheckFailure | None:
    """권한 회수나 일시 장애가 명시된 경우에만 사유를 구분한다."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "source_unavailable"
    if isinstance(exc, ResourceReadError):
        if exc.code == "revoked":
            return "access_revoked"
        if exc.code == "unavailable":
            return "source_unavailable"
    return None


OFFER_HINT = (
    "대상과 후보 시간은 확인했지만 사용자에게 제안한 선택이 없습니다. "
    "확인한 조건 안에서 승인 요청이 가능한지 다시 판단하세요. "
    "전화하거나 예약과 일정을 바꾸지 마세요."
)


@dataclass
class CheckFindings:
    """두 조회는 병렬 실행할 수 있다. 재시도한 쪽의 이전 근거만 비운다."""

    target: CheckIssue | None = None
    target_until: datetime | None = None
    support: CheckFailure | None = None
    candidate_until: datetime | None = None
    availability: CheckFailure | None = None
    permission: CheckFailure | None = None
    reviewed: ReviewState | None = None
    evidence_until: datetime | None = None
    choices_until: datetime | None = None
    # 현재 도구가 직접 확인한 두 근거만 쓴다. 재시작 시 대화로부터 재구성하지 않는다.
    available_at: datetime | None = None
    needs_calendar: bool = False
    recheck_offer: Callable[[], Awaitable[bool]] | None = None
    # 모델에게 묻지 않고 제안할 한 가지를 조회 근거에서만 고른다. 근거가 모자라면 None이다.
    direct_option: Callable[[], Option | None] | None = None
    offer_both: bool = False

    @property
    def question_until(self) -> datetime | None:
        if self.choices_until is not None and self.evidence_until is not None:
            return min(self.choices_until, self.evidence_until)
        return self.choices_until or self.evidence_until

    def current(self, now: datetime) -> CheckIssue | None:
        target = self.target if self.target_until is None or now < self.target_until else None
        # 다른 방식이 실제로 유효한 동안만 일부 지원 조회 실패를 안내에서 제외한다.
        support = (
            self.support if self.candidate_until is None or now >= self.candidate_until else None
        )
        if "access_revoked" in (target, support, self.availability, self.permission):
            return "access_revoked"
        availability = self.availability
        if availability == "window_conflict" and self.evidence_until and now >= self.evidence_until:
            availability = None
        return support or target or availability or self.permission

    def review(
        self,
        version: int,
        now: datetime,
        *,
        followup_limit: bool = False,
        can_repair: bool = False,
        used: bool = False,
    ) -> ReviewState:
        # 그래프 저장과 종료 행 작성 사이에 근거가 만료돼도 판정을 다시 내리지 않는다.
        issue = "followup_limit" if followup_limit else self.current(now)
        fact = "met" if issue == "call_unsupported" else "unknown"
        if (
            not issue
            and self.support is None
            and self.recheck_offer is not None
            and self.available_at is not None
            and self.candidate_until is not None
            and now < self.candidate_until
        ):
            fact = "missing"
        review = review_completion(
            version=version,
            facts={"check": fact},
            can_repair=can_repair and not used,
            hint=OFFER_HINT,
        )
        saved = ReviewState(
            version=review.version, unmet=list(review.unmet), used=used, repair=review.repair
        )
        if issue:
            saved["check_issue"] = issue
        self.reviewed = saved
        return saved

    async def take_offer_hint(self, pending: ReviewState) -> str | None:
        # 그래프에 보완 요청을 먼저 저장한다. 이 요청을 만든 실행만 한 번 소비한다.
        if not self.recheck_offer or self.reviewed != pending or not pending["repair"]:
            return None
        recheck, self.recheck_offer = self.recheck_offer, None
        return OFFER_HINT if await recheck() else None


async def _read_context(
    task: Task,
    run_id: UUID,
    proposal_id: UUID,
    basis: ProposalEvidence,
    limits: CheckLimits,
    resources: BookingResources,
    now: Callable[[], datetime],
    selection: CheckSelection | None,
    *,
    refreshing: bool = False,
) -> tuple[CheckContext | None, bool]:
    owner = task.scope
    if (
        basis.proposal.proposal_id != proposal_id
        or not valid_basis(basis, now())
        or now() >= limits.dial_before
    ):
        raise ResourceReadError("incomplete")
    source = basis.source
    if (
        basis.proposal.kind == "resource_changed"
        or source is None
        or bool(basis.conflict) != (limits.purpose == "reschedule")
        or (source.facts.deadline and any(w.end > source.facts.deadline for w in limits.windows))
    ):
        raise ResourceReadError("incomplete")
    if owner.account_id and basis.conflict and owner.account_id != basis.conflict.account_id:
        raise ResourceReadError("not_found")
    key = basis.conflict.account_id if basis.conflict else owner.account_id
    # 전체 목록에서는 연결 해제된 계정도 단순히 빠진다. 저장된 선택을 재검사할 때는
    # 같은 계정으로만 좁혀 제공자가 명시한 revoked와 not_found를 구분한다.
    if refreshing and selection and selection.account:
        if key is not None and key != selection.account.account_id:
            raise StaleProblem
        key = selection.account.account_id
    accounts = await resources.list_accounts(owner.model_copy(update={"account_id": key}))
    choices = [a for a in accounts if key is None or a.account_id == key]
    if selection is not None:
        selection.bind(task, run_id, basis, limits)
        if selection.account:
            choices = [a for a in choices if a.account_id == selection.account.account_id]
            if choices != [selection.account]:
                if refreshing and len(choices) <= 1:
                    raise StaleProblem
                raise ResourceReadError("incomplete")
        elif selection.target:
            raise ResourceReadError("incomplete")
    if not choices or (len(choices) > 1 and (selection is None or key is not None)):
        raise ResourceReadError("incomplete")
    ctx = None
    if len(choices) > 1:
        selection.offer(tuple(choices))
    else:
        ctx = CheckContext(
            run_id=run_id,
            task_id=task.task_id,
            owner=owner,
            account=choices[0],
            basis=basis,
            limits=limits,
        )
        if selection is not None:
            selection.account = ctx.account
    # 저장된 선택이나 충돌 계정으로 좁힌 한 건은 최초부터 한 계정이었던 근거가 아니다.
    return ctx, len(accounts) == 1


async def _read_target(
    ctx: CheckContext,
    resources: BookingResources,
    calendar: BookingCalendar,
    phone: BookingPhone,
    now: Callable[[], datetime],
    selection: CheckSelection | None,
    *,
    options: tuple[Option, ...] | None = None,
    findings: CheckFindings | None = None,
    expected_refs: TargetRefs | None = None,
    event_revision: str | None = None,
) -> TargetEvidence | TargetInspection:
    """최초 조회는 모호한 대상을 질문한다. 재검증은 저장된 대상만 허용한다."""
    source = ctx.basis.source
    if source is None:
        raise ResourceReadError("incomplete")
    previous = selection.target if selection else None
    if selection:
        selection.choices = ()
    inspection = await resources.inspect_target(
        ctx.selected,
        TargetQuery(
            resource_id=source.resource_id,
            candidate_event_id=previous.refs.event_id if previous else None,
            previous=previous.refs if previous else None,
        ),
    )
    if not inspection.checked_at <= now() < inspection.valid_until:
        raise ResourceReadError("incomplete")
    if options is not None and inspection.status in ("missing", "multiple"):
        raise StaleProblem
    if inspection.status == "missing" and ctx.limits.purpose == "reschedule":
        return inspection
    if inspection.status == "multiple" and selection and not previous:
        for item in inspection.candidates:
            ctx.check_target(item, now())
        selection.offer(tuple(EventChoice.from_target(c) for c in inspection.candidates))
        return inspection
    if inspection.status != "unique":
        raise ResourceReadError("incomplete")
    item = inspection.candidates[0]
    if item.relation == "unknown":
        raise ResourceReadError("incomplete")
    ctx.check_target(item, now())
    if previous and (item.relation != "same" or EventChoice.from_target(item) != previous):
        raise ValueError("선택한 대상이 바뀌었습니다.")
    if expected_refs is not None and item.refs != expected_refs:
        raise StaleProblem
    if event_revision is not None and (not item.event or item.event.revision != event_revision):
        raise StaleProblem
    if options is not None and selection and selection.target_key:
        if identify_target(ctx.owner, item.refs) != selection.target_key:
            raise StaleProblem
    synced_at = None
    if item.event:
        data = await calendar.list_events(ctx.selected, item.event.window)
        # 동기화 범위가 불충분한 응답으로 원래 충돌이 해소됐다고 판단하지 않는다.
        checked_at = now()
        try:
            ctx.check_conflict(item, data, checked_at)
        except ValueError:
            try:
                ctx.check_period(data, item.event.window, checked_at)
            except ValueError:
                raise ResourceReadError("incomplete") from None
            raise
        synced_at = data.synced_at
    assessed = []
    assessment_error = None
    # 최초에는 두 방식을 독립적으로 조회한다. 재검사는 표시했던 선택만 대상으로 한다.
    modes = options if options is not None else ("inquire_only", "confirm_within_limits")
    for mode in modes:
        try:
            call = ctx.call_for(item, mode)
            support = await phone.assess(ctx.owner, call.requirements)
        except (TimeoutError, ConnectionError):
            if options is not None:
                raise ResourceReadError("unavailable") from None
            if assessment_error is None:
                assessment_error = ResourceReadError("unavailable")
            continue
        except ResourceReadError as exc:
            if options is not None and exc.code != "not_found":
                raise
            if exc.code == "revoked" or (exc.code == "unavailable" and assessment_error is None):
                assessment_error = exc
            continue
        except ValueError:
            # 각 선택은 독립적이다. 확정 제한을 지킬 수 없어도 문의는 가능할 수 있다.
            continue
        if support.status == "unavailable":
            if options is not None:
                raise ResourceReadError("unavailable")
            if now() < support.valid_until and assessment_error is None:
                assessment_error = ResourceReadError("unavailable")
            continue
        assessed.append((call, support))
    # supported 응답도 기한이나 필수 통제 조건 때문에 최종 후보에서 빠질 수 있다.
    if findings is not None and assessment_error is not None:
        findings.support = read_issue(assessment_error)
    return TargetEvidence(
        context=ctx,
        synced_at=synced_at,
        target=item,
        valid_until=inspection.valid_until,
        assessed=tuple(assessed),
    )


def _requires_permissions(target: TargetEvidence, now: datetime) -> bool:
    """문의에는 제공할 정보가 없다. 지원되는 확정 요청에 필요한 권한만 읽는다."""
    return any(
        call.disclosures and support.allows(call.requirements, now)
        for call, support in target.assessed
    )


async def _availability(
    ctx: CheckContext, calendar: BookingCalendar, now: Callable[[], datetime]
) -> datetime | None:
    """후보 전체가 비면 동기화 시각, 겹치는 일정이 있으면 None을 반환한다."""
    synced_at = None
    for period in ctx.limits.windows:
        data = await calendar.list_events(ctx.selected, period)
        try:
            ctx.check_period(data, period, now())
        except ValueError:
            raise ResourceReadError("incomplete") from None
        if synced_at is not None and data.synced_at != synced_at:
            raise ResourceReadError("incomplete")
        synced_at = data.synced_at
        if any(overlaps(event.window, period) for event in data.events):
            return None
    return synced_at


async def refresh_candidate(
    *,
    task: Task,
    run_id: UUID,
    proposal_id: UUID,
    limits: CheckLimits,
    proposals: ProposalSupport,
    resources: BookingResources,
    calendar: BookingCalendar,
    phone: BookingPhone,
    permissions: Callable[[], tuple[DisclosurePermission, ...]],
    now: Callable[[], datetime],
    selection: CheckSelection,
    options: tuple[Option, ...],
    expected_refs: TargetRefs | None = None,
    event_revision: str | None = None,
    alternative: TimeWindow | None = None,
) -> ApprovalCandidate:
    """대기를 공개하기 전에 같은 범위에서만 다시 읽는다. 조회 장애는 변경과 구별한다."""
    binding = selection.binding
    if (
        task.source != "proactive"
        or not binding
        or binding.run_id != run_id
        or binding.task_id != task.task_id
        or binding.owner != task.scope
        or not selection.account
        or selection.question_id
        or selection.choices
        or not options
    ):
        raise StaleProblem
    # 조회 중인 공개 대기나 사용자 선택을 갱신하지 않는다.
    selection = selection.model_copy()
    try:
        basis = await proposals.inspect(task.scope, proposal_id)
        if basis.hold_state == "unknown":
            raise ResourceReadError("incomplete")
        if (
            basis.proposal.proposal_id != proposal_id
            or basis.hold_state != "accepted"
            or basis.state != "active"
            or basis_digest(basis, limits) != binding.digest
            or now() >= min(basis.proposal.expires_at, limits.dial_before)
        ):
            raise StaleProblem
        ctx, _ = await _read_context(
            task, run_id, proposal_id, basis, limits, resources, now, selection, refreshing=True
        )
        if ctx is None:
            raise StaleProblem
        if alternative:
            deadline = basis.source.facts.deadline
            if limits.purpose != "reschedule" or (deadline and alternative.end > deadline):
                raise StaleProblem
            ctx = ctx.model_copy(
                update={"limits": limits.model_copy(update={"windows": (alternative,)})}
            )
        observed = await _read_target(
            ctx,
            resources,
            calendar,
            phone,
            now,
            selection,
            options=options,
            expected_refs=expected_refs,
            event_revision=event_revision,
        )
        if not isinstance(observed, TargetEvidence):
            raise StaleProblem
        synced_at = await _availability(ctx, calendar, now)
        if synced_at is None:
            raise StaleProblem
        if observed.synced_at not in (None, synced_at):
            raise ResourceReadError("incomplete")
        # 일정과 통화 지원을 기다리는 동안 연결 계정의 쓰기 범위나 제안이 바뀔 수 있다.
        await _read_context(
            task, run_id, proposal_id, basis, limits, resources, now, selection, refreshing=True
        )
        current = await proposals.inspect(task.scope, proposal_id)
        if current.hold_state == "unknown":
            raise ResourceReadError("incomplete")
        if current != basis:
            raise StaleProblem
        option = options[-1]
        allowed = permissions() if _requires_permissions(observed, now()) else ()
        candidate = validate_candidate(observed, allowed, option, now())
        if tuple(call.requirements.mode for call in candidate.calls) != options:
            raise StaleProblem
        return candidate.model_copy(update={"operation_id": selection.candidate_id})
    except ResourceReadError as exc:
        if exc.code == "revoked":
            raise RevokedProblem from None
        if exc.code == "not_found":
            raise StaleProblem from None
        raise
    except ValueError:
        raise StaleProblem from None


def check_deadline(basis: ProposalEvidence, limits: CheckLimits) -> datetime:
    """접수와 질문, 재기동 후 입력 대기에 동일한 근거의 유효 기간을 적용한다."""
    until = min(
        limits.dial_before,
        basis.proposal.expires_at,
        basis.reference_until,
        basis.history_complete_until,
        *(period.start for period in limits.windows),
    )
    return min(until, basis.source.facts.starts_at) if basis.conflict else until


async def build_check_tools(
    *,
    task: Task,
    run_id: UUID,
    proposal_id: UUID,
    limits: CheckLimits,
    proposals: ProposalSupport,
    resources: BookingResources,
    calendar: BookingCalendar,
    phone: BookingPhone,
    permissions: Callable[[], tuple[DisclosurePermission, ...]],
    now: Callable[[], datetime],
    record_candidate: Callable[[UUID, ApprovalCandidate], None],
    selection: CheckSelection | None = None,
    accepted_basis: ProposalEvidence | None = None,
    findings: CheckFindings | None = None,
    supports_v2: bool = False,
    inquiry_target: Callable[[CheckContext], TargetRefs | None] | None = None,
    offer_both: bool = False,
) -> list[ToolSpec]:
    """접수 전 점검 또는 이미 접수한 실행의 확인용 도구를 구성한다.

    offer_both면 문의와 확정을 모두 지원할 때 사용자가 두 선택을 함께 본다. 모델이 문의만 골라
    확정할 수 있다는 사실을 감추지 못한다.
    """
    if task.source != "proactive":
        raise ValueError("제안에서 시작한 업무가 필요합니다.")
    owner = task.scope
    read_by = read_deadline()
    deadline = limits.dial_before
    expected = None
    if accepted_basis is not None:
        expected = accepted_basis.model_copy(update={"hold_state": "accepted"})
        if accepted_basis.hold_state != "clear" or not valid_basis(expected, now()):
            raise ResourceReadError("incomplete")
        deadline = check_deadline(expected, limits)
    basis = await read_with_limit(
        now,
        deadline,
        lambda: proposals.inspect(owner, proposal_id),
        read_by=read_by,
        preapproval=True,
    )
    if expected is not None and basis != expected:
        raise ResourceReadError("incomplete")
    if (expected is None and basis.hold_state != "clear") or not valid_basis(basis, now()):
        raise ResourceReadError("incomplete")
    # 새 질문은 답을 받은 뒤에도 같은 제안을 검증할 수 있는 기간에만 유효하다.
    read_until = check_deadline(basis, limits)
    # 취소를 늦게 처리하는 조회는 실행에 저장할 선택을 직접 변경할 수 없다.
    pending = selection.model_copy() if selection else None
    if inquiry_target and (
        accepted_basis is None or not supports_v2 or pending != CheckSelection()
    ):
        inquiry_target = None
    ctx, single_account = await read_with_limit(
        now,
        read_until,
        lambda: _read_context(task, run_id, proposal_id, basis, limits, resources, now, pending),
        read_by=read_by,
        preapproval=True,
    )
    if selection is not None:
        selection.binding = pending.binding
        selection.account = pending.account
        selection.choices = pending.choices
    findings = findings or CheckFindings()
    findings.evidence_until = read_until
    findings.offer_both = offer_both
    # 서로 다른 조회는 어느 순서든 가능하다. 재조회가 실패하면 옛 근거를 재사용하지 않는다.
    target_lock, calendar_lock = asyncio.Lock(), asyncio.Lock()
    target: TargetEvidence | None = None

    def check_run(runtime: ToolRuntime[RunTrace]):
        trace = runtime.context
        if (
            trace.run_id != run_id
            or trace.task.task_id != task.task_id
            or trace.task.scope != owner
            or trace.task.source != "proactive"
        ):
            raise ResourceReadError("not_found")

    async def check_basis():
        try:
            current = await proposals.inspect(owner, proposal_id)
        except StaleProblem:
            raise ResourceReadError("incomplete") from None
        if current != basis or not valid_basis(current, now()) or now() >= limits.dial_before:
            raise ResourceReadError("incomplete")

    async def read_current[T](read: Callable[[], Awaitable[T]]) -> T:
        async def checked() -> T:
            await check_basis()
            result = await read()
            await check_basis()
            return result

        return await read_with_limit(now, read_until, checked, preapproval=True)

    @tool(response_format="content_and_artifact")
    async def inspect_booking(runtime: ToolRuntime[RunTrace]) -> tuple[str, ToolOutcome]:
        """현재 제안의 예약 대상과 문의·확정 지원 여부만 확인합니다. 발신하지 않습니다."""
        nonlocal target
        check_run(runtime)
        if ctx is None:
            return selection.instruction, ToolOutcome.SUCCEEDED
        async with target_lock:
            target = None
            findings.recheck_offer = None
            findings.target = findings.target_until = findings.permission = None
            findings.choices_until = None
            findings.support = findings.candidate_until = None
            try:
                pending_target = selection.model_copy() if selection else None
                assessment = CheckFindings()
                observed = await read_current(
                    lambda: _read_target(
                        ctx, resources, calendar, phone, now, pending_target, findings=assessment
                    )
                )
                # 마지막 제안 재검증을 기다리는 동안 만료된 선택지는 사본에서 꺼내지 않는다.
                until = min(observed.valid_until, read_until)
                if now() >= until:
                    raise ResourceReadError("incomplete")
                if selection is not None:
                    selection.choices = pending_target.choices
                findings.support = assessment.support
                if isinstance(observed, TargetInspection):
                    if observed.status == "multiple":
                        findings.choices_until = until
                        return selection.instruction, ToolOutcome.SUCCEEDED
                    if observed.status != "missing":
                        raise ResourceReadError("incomplete")
                    findings.target, findings.target_until = "target_missing", until
                    return (
                        "캘린더에서 옮길 기존 예약 일정을 찾지 못했습니다. 다른 일정을 대신 변경할 수 없습니다.",
                        ToolOutcome.FAILED,
                    )
                # 한 방식이라도 지원 여부를 읽지 못했으면 지원 수단이 없다고 단정하지 않는다.
                checked_at = now()
                unsupported = {
                    call.requirements.mode: min(until, support.valid_until)
                    for call, support in observed.assessed
                    if support.status == "unsupported"
                    and checked_at < min(until, support.valid_until)
                }
                if len(unsupported) == 2:
                    findings.target, findings.target_until = (
                        "call_unsupported",
                        min(unsupported.values()),
                    )
                    return (
                        "문의와 확정 모두 지원하지 않아 전화하지 않았습니다.",
                        ToolOutcome.SUCCEEDED,
                    )
                if deadline := unsupported.get("confirm_within_limits"):
                    findings.target, findings.target_until = "confirmation_unsupported", deadline
                allowed = ()
                if _requires_permissions(observed, checked_at):
                    try:
                        allowed = permissions()
                    except (ResourceReadError, ValueError, TimeoutError, ConnectionError) as exc:
                        # 확정용 정보 제공은 허용하지 않는다. 문의는 자체 근거로 계속 검증한다.
                        findings.permission = read_issue(exc)
                candidate = validate_candidate(observed, allowed, "confirm_within_limits", now())
                findings.candidate_until = candidate.expires_at
            except (ResourceReadError, ValueError, TimeoutError, ConnectionError) as exc:
                if issue := read_issue(exc):
                    findings.target, findings.target_until = issue, None
                if selection:
                    selection.choices = ()
                return "예약 대상이나 허용된 통화 방식을 확인할 수 없습니다.", ToolOutcome.FAILED
            target = observed
            findings.recheck_offer = lambda: recheck_offer(candidate)
            findings.needs_calendar = (
                limits.calendar_before is not None
                and candidate.calls[-1].requirements.mode == "confirm_within_limits"
            )
            if findings.target == "confirmation_unsupported":
                return (
                    "이 조건으로 바로 확정할 수 없습니다. 가능한 시간만 묻는 문의(inquire_only)를 "
                    "별도로 제안할 수 있습니다. 아직 전화하지 않았습니다.",
                    ToolOutcome.SUCCEEDED,
                )
            if offer_both and len(candidate.calls) == 2:
                return (
                    "문의와 확정을 모두 지원합니다. 사용자가 둘 중에서 고르도록 "
                    "confirm_within_limits로 한 번만 제안하세요. 아직 전화하지 않았습니다.",
                    ToolOutcome.SUCCEEDED,
                )
            choices = ", ".join(c.requirements.mode for c in candidate.calls)
            return (
                f"가능한 통화 방식은 {choices}입니다. 아직 전화하지 않았습니다.",
                ToolOutcome.SUCCEEDED,
            )

    @tool(response_format="content_and_artifact")
    async def check_availability(runtime: ToolRuntime[RunTrace]) -> tuple[str, ToolOutcome]:
        """제안에서 허용한 시간대 전체가 비어 있는지 조회합니다. 일정을 바꾸지 않습니다."""
        check_run(runtime)
        if ctx is None:
            return selection.instruction, ToolOutcome.SUCCEEDED
        async with calendar_lock:
            findings.available_at = None
            findings.availability = None
            try:
                synced_at = await read_current(lambda: _availability(ctx, calendar, now))
                if synced_at is None:
                    # 한 구간의 겹침만으로 다른 후보까지 불가능하다고 판단하지 않는다.
                    findings.availability = "window_conflict"
                    return (
                        "후보 시간대에 다른 일정이 겹쳐 현재 조건으로는 제안할 수 없습니다.",
                        ToolOutcome.SUCCEEDED,
                    )
            except (ResourceReadError, ValueError, TimeoutError, ConnectionError) as exc:
                findings.availability = read_issue(exc)
                return "일정을 빠짐없이 확인할 수 없습니다.", ToolOutcome.FAILED
            findings.available_at = synced_at
            return "조회한 시간대에 다른 일정이 없습니다.", ToolOutcome.SUCCEEDED

    def candidate_for(arguments: Arguments) -> ApprovalCandidate:
        if set(arguments) != {"option"} or arguments["option"] not in (
            "inquire_only",
            "confirm_within_limits",
        ):
            raise ValueError("지원하는 통화 방식 하나를 제안하세요.")
        if (
            not target
            or findings.available_at is None
            or target.synced_at not in (None, findings.available_at)
            or target_lock.locked()
            or calendar_lock.locked()
        ):
            raise ValueError("예약 대상과 후보 시간부터 확인하세요.")
        confirm = arguments["option"] == "confirm_within_limits"
        if confirm:
            findings.permission = None
        try:
            allowed = permissions() if confirm and _requires_permissions(target, now()) else ()
        except (ValueError, ResourceReadError, TimeoutError, ConnectionError) as exc:
            # prepare의 예외 문구는 모델이 읽는다. 제공자 응답을 그대로 넘기지 않는다.
            findings.permission = read_issue(exc)
            raise ValueError("정보 제공 권한을 다시 확인해야 합니다.") from None
        candidate = validate_candidate(target, allowed, arguments["option"], now())
        if candidate.calls[-1].requirements.mode != arguments["option"]:
            raise ValueError("확정 조건을 확인할 수 없습니다. 문의만 별도로 제안할 수 있습니다.")
        if offer_both and not confirm and confirmable():
            raise ValueError(
                "확정도 할 수 있습니다. 사용자가 고르도록 confirm_within_limits로 제안하세요."
            )
        return candidate

    def confirmable() -> bool:
        try:
            candidate_for({"option": "confirm_within_limits"})
        except ValueError:
            return False
        return True

    def direct_option() -> Option | None:
        item = target.target if target else None
        if (
            not item
            or item.relation != "first"
            or item.refs != original_refs
            or not basis.source
            or (item.event and item.event.revision != basis.source.revision)
            or findings.support
            or findings.permission
            or findings.availability
        ):
            return None
        if offer_both and findings.target is None and confirmable():
            return "confirm_within_limits"
        # 한쪽의 조회 실패로 문의만 남은 경우와 확정 미지원을 직접 확인한 경우를 구별한다.
        if (
            not sole_inquiry
            or item.writable_fields
            or item.calendar_support
            or findings.target != "confirmation_unsupported"
            or not findings.target_until
            or now() >= findings.target_until
        ):
            return None
        try:
            candidate = candidate_for({"option": "inquire_only"})
        except ValueError:
            return None
        if len(candidate.calls) == 1 and candidate.expires_at <= findings.target_until:
            return "inquire_only"
        return None

    sole_inquiry = bool(
        ctx
        and not ctx.account.writable_fields
        # 문의 전용 원본은 모든 구간을 한꺼번에 묻는다. 두 선택을 주는 경로는 그대로 둔다.
        and (not offer_both or len(limits.windows) == 1)
        and not limits.disclosures
        and limits.calendar_before is None
    )
    if (
        inquiry_target
        and ctx
        and single_account
        and (sole_inquiry or offer_both)
        and (original_refs := inquiry_target(ctx)) is not None
    ):
        findings.direct_option = direct_option
    else:
        findings.direct_option = None

    async def recheck_offer(original: ApprovalCandidate) -> bool:
        # 같은 대상·선택·권한만 재검사한다. 원본이 바뀌면 모델에 보완을 요청하지 않는다.
        if not selection or selection.choices or selection.question_id or not target:
            return False
        req = original.calls[-1].requirements
        if not supports_v2 and needs_detailed_terms(
            options=len(original.calls),
            duration=req.duration_minutes,
            expires=min(original.expires_at, now() + APPROVAL_TTL),
            dial=req.dial_before,
            confirm=req.confirm_before,
            calendar=limits.calendar_before,
        ):
            return False
        try:
            modes = tuple(call.requirements.mode for call in original.calls)
            if candidate_for({"option": modes[-1]}).calls != original.calls:
                return False
            fresh = await read_with_limit(
                now,
                original.expires_at,
                lambda: refresh_candidate(
                    task=task,
                    run_id=run_id,
                    proposal_id=proposal_id,
                    limits=limits,
                    proposals=proposals,
                    resources=resources,
                    calendar=calendar,
                    phone=phone,
                    permissions=permissions,
                    now=now,
                    selection=selection,
                    options=modes,
                    expected_refs=original.target.refs,
                    event_revision=original.target.event.revision
                    if original.target.event
                    else None,
                ),
                preapproval=True,
            )
            checked = now()
            return (
                checked < min(original.expires_at, checked + APPROVAL_TTL) <= fresh.expires_at
                and original.calls == fresh.calls
                and target_digest(original.context.account, original.target)
                == target_digest(fresh.context.account, fresh.target)
            )
        except RevokedProblem:
            findings.permission = "access_revoked"
        except (StaleProblem, ResourceReadError, ValueError, TimeoutError, ConnectionError) as exc:
            findings.availability = read_issue(exc)
        return False

    def prepare(arguments: Arguments) -> Arguments:
        candidate_for(arguments)
        return arguments

    def preview(action: Action) -> ApprovalPreview:
        nonlocal target
        if (
            action.task_id != task.task_id
            or action.scope != owner
            or action.tool_name != propose_booking.name
            or not target
        ):
            raise ValueError("다른 실행의 제안입니다.")
        candidate = candidate_for(action.arguments)
        # 일반 승인으로는 실행할 수 없다. 예약 전용 결정 경로가 연결되기 전 내부 점검용이다.
        preview = ApprovalPreview(
            title="예약 가능 여부 확인",
            fields=(ApprovalField(label="제안", value=candidate.objective),),
            notice="확인 단계입니다. 이 화면에서는 전화하거나 일정을 바꿀 수 없습니다.",
            approve_label="확인",
        )
        draft = candidate.model_copy(update={"operation_id": action.operation_id})
        key = (
            identify_target(owner, candidate.target.refs)
            if limits.purpose == "reschedule"
            else None
        )
        record_candidate(action.operation_id, draft)
        if selection is not None:
            selection.target_key = key
            selection._draft = draft
            target = findings.available_at = (
                None  # 폐기 후 같은 호출의 조회 근거를 재사용하지 않는다.
            )
        return preview

    @tool
    async def propose_booking(
        option: Option, *, action: Annotated[Action, InjectedToolArg]
    ) -> ToolResult:
        """조회한 조건 안에서 문의 또는 예약 확정을 제안합니다. 이 도구는 실행할 수 없습니다."""
        raise ActionConflict("확인 단계에서는 발신이나 변경을 실행할 수 없습니다.")

    return [
        ToolSpec(tool=inspect_booking, needs_approval=False, display_name="예약 대상 확인"),
        ToolSpec(tool=check_availability, needs_approval=False, display_name="후보 시간 확인"),
        ToolSpec(
            tool=propose_booking,
            needs_approval=True,
            display_name="예약 제안",
            prepare=prepare,
            preview=preview,
        ),
    ]
