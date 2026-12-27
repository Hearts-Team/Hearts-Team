"""한 실행의 허용된 조회와 제안만 기존 Agent Loop에 주입한다."""

import asyncio
from collections.abc import Callable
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
from app.contracts.booking import DisclosurePermission, TargetQuery, TargetRefs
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

from .check_selection import EventChoice, basis_digest
from .check_state import identify_target
from .checks import (
    ApprovalCandidate,
    CheckContext,
    CheckLimits,
    CheckSelection,
    TargetEvidence,
    overlaps,
    valid_basis,
    validate_candidate,
)
from .trace import RunTrace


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
) -> CheckContext | None:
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
    accounts = await resources.list_accounts(owner)
    key = basis.conflict.account_id if basis.conflict else owner.account_id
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
    return ctx


async def _read_target(
    ctx: CheckContext,
    resources: BookingResources,
    calendar: BookingCalendar,
    phone: BookingPhone,
    now: Callable[[], datetime],
    selection: CheckSelection | None,
    *,
    options: tuple[Option, ...] | None = None,
    expected_refs: TargetRefs | None = None,
    event_revision: str | None = None,
) -> TargetEvidence | None:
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
    if inspection.status == "multiple" and selection and not previous:
        for item in inspection.candidates:
            ctx.check_target(item, now())
        selection.offer(tuple(EventChoice.from_target(c) for c in inspection.candidates))
        return None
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
    # 최초에는 두 방식을 독립적으로 조회한다. 재검사는 표시했던 선택만 대상으로 한다.
    modes = options if options is not None else ("inquire_only", "confirm_within_limits")
    for mode in modes:
        try:
            call = ctx.call_for(item, mode)
            support = await phone.assess(ctx.owner, call.requirements)
        except (TimeoutError, ConnectionError):
            if options is not None:
                raise ResourceReadError("unavailable") from None
            continue
        except ResourceReadError as exc:
            if options is not None and exc.code != "not_found":
                raise
            continue
        except ValueError:
            # 각 선택은 독립적이다. 확정 제한을 지킬 수 없어도 문의는 가능할 수 있다.
            continue
        if options is not None and support.status == "unavailable":
            raise ResourceReadError("unavailable")
        assessed.append((call, support))
    return TargetEvidence(
        context=ctx,
        synced_at=synced_at,
        target=item,
        valid_until=inspection.valid_until,
        assessed=tuple(assessed),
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
        ctx = await _read_context(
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
        if not observed:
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
        allowed = permissions() if option == "confirm_within_limits" else ()
        candidate = validate_candidate(observed, allowed, option, now())
        if tuple(call.requirements.mode for call in candidate.calls) != options:
            raise StaleProblem
        return candidate.model_copy(update={"operation_id": selection.candidate_id})
    except ResourceReadError as exc:
        if exc.code in ("not_found", "revoked"):
            raise StaleProblem from None
        raise
    except ValueError:
        raise StaleProblem from None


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
    record_unsupported: Callable[[datetime | None], None] | None = None,
) -> list[ToolSpec]:
    """접수 전 점검 또는 이미 접수한 실행의 확인용 도구를 구성한다."""
    if task.source != "proactive":
        raise ValueError("제안에서 시작한 업무가 필요합니다.")
    owner = task.scope
    basis = await proposals.inspect(owner, proposal_id)
    if accepted_basis is not None:
        if accepted_basis.hold_state != "clear" or basis != accepted_basis.model_copy(
            update={"hold_state": "accepted"}
        ):
            raise ResourceReadError("incomplete")
    elif basis.hold_state != "clear":
        raise ResourceReadError("incomplete")
    ctx = await _read_context(task, run_id, proposal_id, basis, limits, resources, now, selection)
    # 서로 다른 조회는 어느 순서든 가능하다. 재조회가 실패하면 옛 근거를 재사용하지 않는다.
    target_lock, calendar_lock = asyncio.Lock(), asyncio.Lock()
    target: TargetEvidence | None = None
    available_at: datetime | None = None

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

    @tool(response_format="content_and_artifact")
    async def inspect_booking(runtime: ToolRuntime[RunTrace]) -> tuple[str, ToolOutcome]:
        """현재 제안의 예약 대상과 문의·확정 지원 여부만 확인합니다. 발신하지 않습니다."""
        nonlocal target
        check_run(runtime)
        if ctx is None:
            return selection.instruction, ToolOutcome.SUCCEEDED
        async with target_lock:
            target = None
            if record_unsupported:
                record_unsupported(None)
            try:
                await check_basis()
                observed = await _read_target(ctx, resources, calendar, phone, now, selection)
                await check_basis()
                if observed is None:
                    return selection.instruction, ToolOutcome.SUCCEEDED
                # 한 방식이라도 지원 여부를 읽지 못했으면 지원 수단이 없다고 단정하지 않는다.
                if len(observed.assessed) == 2 and all(
                    s.status == "unsupported" for _, s in observed.assessed
                ):
                    until = min(
                        observed.valid_until,
                        basis.proposal.expires_at,
                        basis.reference_until,
                        limits.dial_before,
                        *(s.valid_until for _, s in observed.assessed),
                    )
                    if now() < until:
                        if record_unsupported:
                            record_unsupported(until)
                        return (
                            "문의와 확정 모두 지원하지 않아 전화하지 않았습니다.",
                            ToolOutcome.SUCCEEDED,
                        )
                candidate = validate_candidate(
                    observed, permissions(), "confirm_within_limits", now()
                )
            except (ResourceReadError, ValueError):
                if selection:
                    selection.choices = ()
                return "예약 대상이나 허용된 통화 방식을 확인할 수 없습니다.", ToolOutcome.FAILED
            target = observed
            choices = ", ".join(c.requirements.mode for c in candidate.calls)
            return (
                f"가능한 통화 방식은 {choices}입니다. 아직 전화하지 않았습니다.",
                ToolOutcome.SUCCEEDED,
            )

    @tool(response_format="content_and_artifact")
    async def check_availability(runtime: ToolRuntime[RunTrace]) -> tuple[str, ToolOutcome]:
        """제안에서 허용한 시간대 전체가 비어 있는지 조회합니다. 일정을 바꾸지 않습니다."""
        nonlocal available_at
        check_run(runtime)
        if ctx is None:
            return selection.instruction, ToolOutcome.SUCCEEDED
        async with calendar_lock:
            available_at = None
            try:
                await check_basis()
                synced_at = await _availability(ctx, calendar, now)
                if synced_at is None:
                    return "후보 시간에 일정이 있습니다.", ToolOutcome.SUCCEEDED
                await check_basis()
            except (ResourceReadError, ValueError):
                return "일정을 빠짐없이 확인할 수 없습니다.", ToolOutcome.FAILED
            available_at = synced_at
            return "조회한 시간대에 다른 일정이 없습니다.", ToolOutcome.SUCCEEDED

    def candidate_for(arguments: Arguments) -> ApprovalCandidate:
        if set(arguments) != {"option"} or arguments["option"] not in (
            "inquire_only",
            "confirm_within_limits",
        ):
            raise ValueError("지원하는 통화 방식 하나를 제안하세요.")
        if (
            not target
            or available_at is None
            or target.synced_at not in (None, available_at)
            or target_lock.locked()
            or calendar_lock.locked()
        ):
            raise ValueError("예약 대상과 후보 시간부터 확인하세요.")
        try:
            allowed = permissions() if arguments["option"] == "confirm_within_limits" else ()
        except (ValueError, ResourceReadError):
            # prepare의 예외 문구는 모델이 읽는다. 제공자 응답을 그대로 넘기지 않는다.
            raise ValueError("정보 제공 권한을 다시 확인해야 합니다.") from None
        candidate = validate_candidate(target, allowed, arguments["option"], now())
        if candidate.calls[-1].requirements.mode != arguments["option"]:
            raise ValueError("확정을 지원하지 않습니다. 문의만 별도로 제안할 수 있습니다.")
        return candidate

    def prepare(arguments: Arguments) -> Arguments:
        candidate_for(arguments)
        return arguments

    def preview(action: Action) -> ApprovalPreview:
        nonlocal target, available_at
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
            target = available_at = None  # 폐기 후 같은 호출의 조회 근거를 재사용하지 않는다.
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
