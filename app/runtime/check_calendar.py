"""전화로 확정한 예약의 별도 일정 요청을 같은 계정·원본으로 한 번만 보낸다."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from app.contracts import Action, TimeWindow, ToolResult, Verification
from app.contracts.booking import TargetQuery
from app.contracts.interfaces import DispatchGate, ExecutionClaim, OperationStore, StoredOperation
from app.contracts.operations import DispatchState, RecheckPolicy, ResourceReadError
from app.contracts.proactivity import StaleProblem

from .check_approval import SavedCandidate, target_digest
from .check_selection import basis_digest
from .checks import CheckContext, overlaps, read_deadline, read_with_limit
from .executor import TRANSPORT_ERRORS, ResourceActions
from .grants import CalendarPromise, Grant, calendar_promise
from .proposal_source import StoredProposalSource
from .recovery import recover_change, unknown

if TYPE_CHECKING:
    from .check_requests import CheckInputs


def _bound_window(
    action: Action, grant: Grant, candidate: SavedCandidate
) -> tuple[CalendarPromise, TimeWindow]:
    promise = calendar_promise(grant, candidate)
    changes = action.arguments.get("changes")
    if (
        action.task_id != grant.task_id
        or action.tool_name != "update_booking_calendar"
        or action.operation_id == grant.phone.operation_id
        or action.scope != grant.owner.model_copy(update={"account_id": promise.account_id})
        or action.expected_revision != promise.expected_revision
        or set(action.arguments) != {"event_id", "changes"}
        or action.arguments["event_id"] != promise.event_id
        or not isinstance(changes, dict)
        or not all(isinstance(v, str) for v in changes.values())
    ):
        raise ValueError("승인된 원래 일정 작업과 다릅니다.")
    window = TimeWindow.model_validate(changes)
    if not grant.phone.requirements.allows_window(window):
        raise ValueError("승인된 전체 예약 구간이 아닙니다.")
    return promise, window


async def verify_calendar(
    action: Action,
    grant: Grant,
    candidate: SavedCandidate,
    inputs: "CheckInputs",
    now: Callable[[], datetime],
) -> tuple[RecheckPolicy, datetime]:
    """C 진입 전과 최초 선점 직후에 같은 검사를 한다. 다른 후보 시간은 읽지 않는다."""
    promise, window = _bound_window(action, grant, candidate)
    if now() >= promise.send_before:
        raise ValueError("일정 반영 기한이 지났습니다.")
    accounts = await inputs.resources.list_accounts(grant.owner)
    linked = [a for a in accounts if a.account_id == promise.account_id]
    if len(linked) != 1 or not set(promise.fields) <= set(linked[0].writable_fields):
        raise ValueError("승인된 계정의 일정 수정 권한을 확인할 수 없습니다.")

    provider = inputs.proposals
    inspect = (
        provider.inspect_reference
        if isinstance(provider, StoredProposalSource)
        else provider.inspect
    )
    basis = await inspect(grant.owner, candidate.proposal_id)
    if basis.state == "expired" and now() >= basis.proposal.expires_at:
        # 이미 승인된 C에는 신규 제안의 접수 마감을 적용하지 않는다.
        basis = basis.model_copy(update={"state": "active"})
    if (
        not basis.source
        or basis.hold_state != "accepted"
        or basis_digest(basis, inputs.limits) != grant.basis_digest
    ):
        raise ValueError("승인된 원인과 조회 범위가 달라졌습니다.")
    context = CheckContext(
        owner=grant.owner,
        run_id=grant.run_id,
        task_id=grant.task_id,
        account=linked[0],
        basis=basis,
        limits=inputs.limits,
    )
    inspection = await inputs.resources.inspect_target(
        action.scope,
        TargetQuery(
            resource_id=basis.source.resource_id,
            candidate_event_id=promise.event_id,
            previous=candidate.target_refs,
        ),
    )
    if inspection.status != "unique" or len(inspection.candidates) != 1:
        raise ValueError("원래 일정 한 건을 확인할 수 없습니다.")
    target = inspection.candidates[0]
    context.check_target(target, now())
    support = target.calendar_support
    if (
        target.relation != "same"
        or target_digest(context.account, target) != grant.target_digest
        or target.refs != candidate.target_refs
        or not target.event
        or target.event.revision != action.expected_revision
        or not target.matches_call(grant.phone.requirements)
        or not target.matches_update(action.arguments, window)
        or not set(promise.fields) <= set(target.writable_fields)
        or not support
        or support.recheck.available_until <= promise.send_before
    ):
        raise ValueError("일정 대상·버전 또는 쓰기 조건이 달라졌습니다.")

    snapshot = await inputs.calendar.list_events(action.scope, window)
    at = now()
    context.check_period(snapshot, window, at)
    if (
        not inspection.checked_at <= at < inspection.valid_until
        or at >= min(promise.send_before, basis.reference_until, window.start)
        or not support.can_update(at)
        or any(overlaps(event.window, window) for event in snapshot.events)
    ):
        raise ValueError("일정 변경 근거가 만료됐거나 확정된 구간에 다른 일정이 있습니다.")

    policy = support.recheck.model_copy(
        update={"available_until": min(support.recheck.available_until, basis.reference_until)}
    )
    return policy, min(
        promise.send_before, policy.available_until, inspection.valid_until, window.start
    )


def _matches_interval(action: Action, check: Verification) -> bool:
    """저장된 성공과 새 확인 모두 원래 시작과 종료를 입증해야 한다."""
    evidence = check.evidence
    revision = evidence.get("revision")
    if (
        not isinstance(revision, str)
        or not revision.strip()
        or revision == action.expected_revision
        or ("event_id" in evidence and evidence["event_id"] != action.arguments["event_id"])
        or ("account_id" in evidence and evidence["account_id"] != str(action.scope.account_id))
    ):
        return False
    if not all(isinstance(evidence.get(field), str) for field in ("start", "end")):
        return False
    try:
        actual = TimeWindow(start=evidence["start"], end=evidence["end"])
    except ValueError:
        return False
    return actual == TimeWindow.model_validate(action.arguments["changes"])


@dataclass(kw_only=True)
class CalendarRead:
    """최초 확인과 복구가 공유하는 일정 원본 조회 한 번의 허용 조건."""

    grant: Grant
    inputs: "CheckInputs"
    entered_at: datetime
    now: Callable[[], datetime]
    read_until: datetime
    attempted: bool = field(default=False, init=False)
    observed_at: datetime | None = field(default=None, init=False)

    async def fetch[T](self, lookup: Callable[[], Awaitable[T]]) -> T:
        # 원본 읽기 실패만 다음 조회 간격에 맞춘다. 선점·검증 저장 응답 유실과 구분한다.
        try:
            return await read_with_limit(self.now, self.read_until, lookup)
        except TRANSPORT_ERRORS:
            raise ResourceReadError("unavailable") from None

    async def allowed(self) -> bool:
        if not self.entered_at <= self.now() < self.read_until:
            return False
        accounts = await self.fetch(lambda: self.inputs.resources.list_accounts(self.grant.owner))
        if sum(a.account_id == self.grant.account_id for a in accounts) != 1:
            raise ResourceReadError("revoked")
        observed = self.now()
        if not self.entered_at <= observed < self.read_until:
            return False
        self.observed_at = observed
        return True

    def matches(self, action: Action, check: Verification) -> bool:
        return self.entered_at <= check.checked_at <= self.now() and _matches_interval(
            action, check
        )

    async def verify(self, action: Action) -> Verification:
        if self.attempted or not self.entered_at <= self.now() < self.read_until:
            raise TimeoutError
        self.attempted = True
        check = await self.fetch(lambda: self.inputs.calendar.verify(action))
        # 미래 관측을 UNKNOWN으로라도 저장하면 이후의 올바른 관측을 덮게 된다.
        if not self.entered_at <= check.checked_at <= self.now():
            raise ResourceReadError("incomplete")
        return check

    async def recover(self, action: Action, store: OperationStore) -> ToolResult:
        return await recover_change(
            action,
            _CalendarStore(store, self),
            self,
            require_proof=True,
            proof=self.matches,
            read_allowed=self.allowed,
        )


@dataclass(frozen=True)
class _CalendarStore:
    """실행권 조회만 제한한다. 선점과 쓰기 저장은 응답까지 기다린다."""

    store: OperationStore
    read: CalendarRead

    async def lookup(self, action: Action) -> StoredOperation | None:
        return await self.read.fetch(lambda: self.store.lookup(action))

    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation:
        return await self.store.try_claim(action)

    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None:
        await self.store.record_result(claim, result)

    async def record_verification(self, action: Action, verification: Verification) -> None:
        await self.store.record_verification(action, verification)


async def invoke_calendar(
    action: Action,
    candidate: SavedCandidate,
    store: OperationStore,
    gate: DispatchGate,
    *,
    read: CalendarRead,
    recover: bool,
    authorized: Callable[[], Awaitable[bool]] | None = None,
    record_dispatch: Callable[[DispatchState], None] | None = None,
) -> ToolResult:
    """C에 최초 진입한 호출만 선점한다. 응답 유실과 복구는 같은 Action을 조회만 한다."""
    action = action.model_copy(deep=True)
    grant, inputs, now = read.grant, read.inputs, read.now
    promise, _ = _bound_window(action, grant, candidate)

    async def send_deadline(current: Action) -> datetime | None:
        if authorized is None or gate.send_before > promise.send_before or not gate.allows(now()):
            return None
        read_by = read_deadline()
        try:
            _, deadline = await read_with_limit(
                now,
                gate.send_before,
                lambda: verify_calendar(current, grant, candidate, inputs, now),
                read_by=read_by,
            )
            # 전송 전에 마지막으로 저장된 실행 버전과 취소 여부도 대조한다.
            current_entry = await read_with_limit(
                now, min(deadline, gate.send_before), authorized, read_by=read_by
            )
            if current_entry is not True:
                return None
        except (ValueError, ResourceReadError, StaleProblem, *TRANSPORT_ERRORS):
            return None
        at = now()
        return deadline if gate.allows(at) and at < deadline else None

    actions = ResourceActions(
        reader=inputs.resources,
        writer=inputs.resources,
        verifier=read,
        store=_CalendarStore(store, read),
        target_ref=lambda _: candidate.target_refs.target_ref,
        send_deadline=send_deadline,
        proof=read.matches,
        read_allowed=read.allowed,
        record_dispatch=record_dispatch,
    )
    if not recover:
        try:
            return await actions.invoke(action, gate=gate)
        except ResourceReadError:
            return unknown(action)
        except TRANSPORT_ERRORS:
            pass
    try:
        return await read.recover(action, store)
    except (ResourceReadError, *TRANSPORT_ERRORS):
        return unknown(action)
