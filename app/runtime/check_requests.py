"""제안 확인 전용 접수. 한 프로세스의 실행 목록과 영속 접수 기록을 연결한다."""

import asyncio
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from langchain_core.language_models import BaseChatModel

from app.contracts import (
    BookingApproval,
    BookingApprovalView,
    BookingDecision,
    ProposalCheck,
    Scope,
)
from app.contracts.booking import DisclosurePermission
from app.contracts.interfaces import (
    BookingCalendar,
    BookingPhone,
    BookingResources,
    ProposalSupport,
)
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalEvidence, StaleProblem
from app.core.config import RUNTIME_RETENTION_MINUTES

from .check_decision import DecisionSubmission
from .check_execution import ExecutionProviders
from .check_rechecks import CheckRechecks
from .check_selection import basis_digest
from .check_state import CheckState, ClosedCheck, requires_v2
from .check_store import CheckConflict, CheckCorrupt, CheckStore
from .check_tools import CheckFindings, build_check_tools, check_deadline, refresh_candidate
from .checkpoint import Storage
from .checks import (
    ApprovalCandidate,
    CheckLimits,
    ProposalNotRegistered,
    read_deadline,
    read_with_limit,
)
from .demo import DemoModel
from .graph import AgentRuntime
from .proposal_source import StoredProposalSource
from .runs import Run, RunRecord, RunView, run_capacity
from .state import Mode

if TYPE_CHECKING:
    from .check_delivery import DeliveryProviders

RECHECK_SECONDS = 2


@dataclass(frozen=True, kw_only=True)
class CheckInputs:
    """인증된 소유자와 제안에 대해 서버가 허용한 제공자와 조회 범위."""

    proposals: ProposalSupport
    resources: BookingResources
    calendar: BookingCalendar
    phone: BookingPhone
    permissions: Callable[[], tuple[DisclosurePermission, ...]]
    limits: CheckLimits

    def __post_init__(self):
        # 원인 대조는 실행의 한도 비교보다 먼저 이뤄질 수 있다.
        if (
            isinstance(self.proposals, StoredProposalSource)
            and self.proposals.limits != self.limits
        ):
            raise ValueError("저장된 제안과 실행의 조회 한도가 다릅니다.")


class ProposalRegistry:
    """서버 내부에서 조립한 제안을 같은 프로세스의 실행과 결과 조회에 연결한다."""

    def __init__(self, proposals: Mapping[tuple[Scope, UUID], CheckInputs] | None = None):
        self._registered = dict(proposals) if proposals is not None else {}

    def register(self, owner: Scope, proposal_id: UUID, inputs: CheckInputs) -> None:
        # 대기 중인 결정도, 발신 뒤 원본 결과 조회도 다른 제공자로 갈아타면 안 된다.
        if self._registered.setdefault((owner, proposal_id), inputs) is not inputs:
            raise ValueError("이미 등록된 제안의 실행 입력을 교체할 수 없습니다.")

    def lookup(self, owner: Scope, proposal_id: UUID) -> CheckInputs:
        try:
            return self._registered[owner, proposal_id]
        except KeyError:
            raise ProposalNotRegistered from None


@dataclass(frozen=True, kw_only=True)
class CheckProviders:
    inputs: Callable[[Scope, UUID], CheckInputs]
    now: Callable[[], datetime]
    mock_model: Callable[[], BaseChatModel]
    model_mode: Mode = "mock"
    execution: ExecutionProviders | None = None
    delivery: "DeliveryProviders | None" = None

    @classmethod
    def for_proposals(
        cls,
        proposals: Mapping[tuple[Scope, UUID], CheckInputs],
        *,
        now: Callable[[], datetime],
        mock_model: Callable[[], BaseChatModel],
        model_mode: Mode = "mock",
        execution: ExecutionProviders | None = None,
        delivery: "DeliveryProviders | None" = None,
    ) -> "CheckProviders":
        """서버가 지정한 제안별 한도를 고정하고 권한과 원본은 매번 다시 읽는다."""
        return cls(
            inputs=ProposalRegistry(proposals).lookup,
            now=now,
            mock_model=mock_model,
            model_mode=model_mode,
            execution=execution,
            delivery=delivery,
        )

    def can_approve(self, owner: Scope, proposal_id: UUID) -> bool:
        """저장 잠금 안에서도 확인할 수 있는 로컬 상태만 읽는다."""
        if self.execution is None:
            return False
        ready = self.execution.ready
        try:
            return ready is None or ready(owner, proposal_id) is True
        except Exception:
            return False

    def require_ready(self, owner: Scope, proposal_id: UUID) -> None:
        if not self.can_approve(owner, proposal_id):
            raise ResourceReadError("unavailable")


class CheckRequests:
    def __init__(
        self,
        storage: Storage,
        providers: CheckProviders,
        room: Callable[[dict[UUID, Run], int], None],
    ):
        self.storage = storage
        self.providers = providers
        self.ledger = CheckStore(storage, providers.now)
        self.rechecks = CheckRechecks(self)
        self.delivery = None
        if providers.delivery:
            from .check_delivery import CheckDelivery

            self.delivery = CheckDelivery(self, providers.delivery)
        self.reader = AgentRuntime(DemoModel(), checkpointer=storage.saver)
        self.room = room
        self.runs: dict[UUID, Run] = {}
        self._locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
        self._pending: dict[UUID, CheckState] = {}
        self._workers: set[asyncio.Task] = set()
        self._closing = False
        self._shutdown = asyncio.Event()
        self._unverified: dict[UUID, Scope] = {}

    def quarantine(self, run_id: UUID, body: dict):
        self.ledger.quarantined.add(run_id)
        self.ledger.hold_unverified_target(run_id, body)
        try:
            source = body.get("task") or body.get("check") or body["closed_check"]
            self._unverified[run_id] = Scope.model_validate(source["scope"])
        except (KeyError, TypeError, ValueError):
            return  # 소유권조차 확인할 수 없으면 어느 사용자에게도 표시하지 않는다.

    async def _check_quarantine(self, scope: Scope, run_id: UUID):
        if self._unverified.get(run_id) == scope:
            if await self.ledger.body(run_id) is not None:
                raise CheckCorrupt("확인 실행의 대기를 검증할 수 없습니다.")
            self._unverified.pop(run_id, None)
            self.ledger.quarantined.discard(run_id)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def _track(self, coroutine) -> asyncio.Task:
        worker = asyncio.create_task(coroutine)
        self._workers.add(worker)

        def done(task: asyncio.Task):
            self._workers.discard(task)
            if not task.cancelled():
                task.exception()  # 접속이 끊긴 요청도 끝까지 정리한다.

        worker.add_done_callback(done)
        return worker

    def on_result(self, closed: ClosedCheck) -> None:
        self.rechecks.watch(closed)
        if self.delivery:
            self.delivery.wake()

    async def _retry_due(self) -> bool:
        try:
            async with asyncio.timeout(RECHECK_SECONDS):
                await self._shutdown.wait()
        except TimeoutError:
            return not self._closing
        return False

    async def close(self):
        self._closing = True
        self._shutdown.set()
        await self.rechecks.close()
        if self.delivery:
            await self.delivery.close()
        for run in tuple(self.runs.values()):
            if run._submission:
                run._submission.stop_check()
        while self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)

    async def expire_decisions(self) -> None:
        # 결정 또는 실행 근거 보관 중인 행은 실제 만료를 확인하고 자리를 돌려준다.
        cutoff = self.providers.now() - timedelta(minutes=RUNTIME_RETENTION_MINUTES)
        for run in tuple(self.runs.values()):
            state = run.check
            if not state:
                continue
            decision = state.decision or (state.execution and state.execution.decision)
            if decision and decision.decided_at <= cutoff and await run.retained() is False:
                self.runs.pop(run.id, None)

    async def check_proposal(
        self,
        scope: Scope,
        proposal_id: UUID,
        check: ProposalCheck,
        *,
        supports_v2: bool = False,
        log_key_id: UUID | None = None,
        usage_key_id: UUID | None = None,
    ) -> UUID:
        key = scope, proposal_id, check.request_id
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            if existing := await self._lookup(*key):
                return existing
        # 제공자를 기다리는 사이 다른 기기가 이 제안을 접수하거나 보류할 수 있다.
        try:
            inputs = self.providers.inputs(scope, proposal_id)
            self.providers.require_ready(scope, proposal_id)
            if self.providers.now() >= inputs.limits.dial_before:
                raise StaleProblem
            basis = await read_with_limit(
                self.providers.now,
                inputs.limits.dial_before,
                lambda: inputs.proposals.inspect(scope, proposal_id),
            )
        except Exception:
            async with lock:
                if existing := await self._lookup(*key):
                    return existing
            raise

        async def accept():
            async with lock:
                if existing := await self._lookup(*key):
                    return existing
                now = self.providers.now()
                if basis.proposal.proposal_id != proposal_id:
                    raise ResourceReadError("not_found")
                if basis.state != "active" or now >= basis.proposal.expires_at:
                    raise StaleProblem
                if basis.hold_state in ("accepted", "uncertain"):
                    raise CheckConflict
                if now >= inputs.limits.dial_before:
                    raise StaleProblem
                if not basis.can_start(now):
                    raise ResourceReadError("incomplete")
                state = CheckState(
                    run_id=uuid4(),
                    task_id=uuid4(),
                    scope=scope,
                    proposal_id=proposal_id,
                    request_id=check.request_id,
                    model_mode=self.providers.model_mode,
                    supports_v2=supports_v2,
                    problem_key=hashlib.sha256(basis.problem_ref.encode()).hexdigest(),
                    basis_digest=basis_digest(basis, inputs.limits),
                    check_until=check_deadline(basis, inputs.limits),
                )
                run = Run.from_proposal(state, self, log_key_id, usage_key_id)
                return await self._reserve(run, state, basis)

        # HTTP 연결이 끊겨도 이미 보낸 쓰기의 결과를 확인한 뒤에만 자리를 반환한다.
        return await asyncio.shield(self._track(accept()))

    async def _lookup(self, scope: Scope, proposal_id: UUID, request_id: UUID) -> UUID | None:
        if self._closing or any(
            item.scope == scope
            and (item.proposal_id == proposal_id or item.request_id == request_id)
            for item in self._pending.values()
        ):
            raise ResourceReadError("unavailable")
        return await self.ledger.lookup(scope, proposal_id, request_id)

    async def _reserve(self, run: Run, state: CheckState, basis: ProposalEvidence) -> UUID:
        key = state.scope, state.proposal_id, state.request_id
        record = run._recovery_record().model_dump(mode="json")
        until = max(basis.reference_until, basis.proposal.expires_at, basis.reoffer_until)
        await self.expire_decisions()
        self.providers.require_ready(state.scope, state.proposal_id)
        self.room(self.runs, self.pending_count)
        slot = run_capacity().reserve()
        self._pending[run.id] = state
        uncertain = False
        try:
            try:
                winner = await self.ledger.reserve(*key, run.id, record, until)
            except CheckConflict:
                raise
            except (Exception, asyncio.CancelledError):
                if asyncio.current_task().cancelling():
                    raise
                try:
                    winner = await self.ledger.confirm(*key)
                    if winner == run.id and await self.ledger.body(run.id) != record:
                        raise ResourceReadError("unavailable")
                except (Exception, asyncio.CancelledError):
                    if asyncio.current_task().cancelling():
                        raise
                    uncertain = True
                    self._track(self._reconcile(run, state))
                    raise ResourceReadError("unavailable") from None
                if winner is None:
                    raise ResourceReadError("unavailable") from None
            if winner == run.id and not self._closing:
                self._publish(run, slot)
                slot = None
            return winner
        finally:
            if not uncertain:
                self._pending.pop(run.id)
            if slot is not None:
                run_capacity().release(slot)

    def _publish(self, run: Run, slot: asyncio.Event):
        self.runs[run.id] = run
        run._launch(slot=slot)
        run._saved.set_result(True)

    async def _reconcile(self, run: Run, state: CheckState):
        # 쓰기 거래와 같은 잠금으로 미저장이 확인될 때까지 목록 자리만 보존한다.
        try:
            while await self._retry_due():
                try:
                    winner = await self.ledger.confirm(
                        state.scope, state.proposal_id, state.request_id
                    )
                    if winner != run.id:
                        return
                    body = await self.ledger.body(run.id)
                except (CheckConflict, CheckCorrupt):
                    return
                except Exception:
                    continue
                if not self._closing and body == run._recovery_record().model_dump(mode="json"):
                    self._publish(run, run_capacity().reserve())
                return
        finally:
            self._pending.pop(run.id)

    async def decide(self, scope: Scope, run_id: UUID, decision: BookingDecision) -> None:
        run = await self.read_run(scope, run_id, deciding=True)
        if run is None:
            raise ResourceReadError("not_found")
        await self.decide_view(run, decision, booking_v2=True)

    async def decide_view(
        self, run: Run, decision: BookingDecision, *, booking_v2: bool
    ) -> RunView:
        if self._closing:
            raise ResourceReadError("unavailable")
        if run is not self.runs.get(run.id) or run.checks is not self:
            raise CheckConflict
        # 접속 종료는 승인 철회가 아니다. 제출한 전이의 저장 여부까지 확인한다.
        return await asyncio.shield(
            self._track(run.submit_check_decision(decision, booking_v2=booking_v2))
        )

    def resume_uncertain_write(self, submission: DecisionSubmission) -> None:
        async def reconcile():
            while await self._retry_due():
                if await submission.reconcile():
                    return

        self._track(reconcile())

    async def read_run(
        self, scope: Scope, run_id: UUID, *, deciding: bool = False, closed_only: bool = False
    ) -> Run | None:
        """메모리 상태보다 저장된 종료 결과와 보관 기한을 우선한다."""
        await self._check_quarantine(scope, run_id)
        if run_id in self.ledger.quarantined:
            return None
        body = await self.ledger.body(run_id)
        if body is None:
            if run := self.runs.get(run_id):
                await run.retained()
            return None
        if "closed_check" in body:
            closed = ClosedCheck.model_validate(body["closed_check"])
            return Run.from_proposal(closed, self) if closed.scope == scope else None
        if closed_only:
            raise ResourceReadError("unavailable")
        run = self.runs.get(run_id)
        if not run or run.expired or run.task.scope != scope:
            return None
        if deciding:
            # 소유자·보관 확인만 한다. 거절에는 외부 재조회가 없고 승인만 최신 조건을 검사한다.
            if run._submission and run._submission.uncertain:
                raise ResourceReadError("unavailable")
            return run
        if run._submission:
            raise ResourceReadError("unavailable")
        if run.check and run.check.decision:
            saved = RunRecord.model_validate(body)
            saved.validate_check()
            if saved.check != run.check or saved.view_version != run.view_version:
                raise CheckCorrupt("선택 요약과 저장된 결정이 다릅니다.")
        if run.waiting and not run.submitting_answer:
            if (run.pending_question or run.approval).expires_at <= self.providers.now():
                await run.close_wait("expired")
            elif run.approval:
                await self._visible(run, body)
        # 종료 저장이나 재검사가 끝나기 전에는 같은 버전의 빈 화면을 돌려주지 않는다.
        if run.check_unavailable or (run.waiting and run.approval and not run.booking_view):
            raise ResourceReadError("unavailable")
        return run

    async def verify_candidate(
        self,
        run: Run,
        state: CheckState,
        *,
        inputs: CheckInputs | None = None,
        read_by: float | None = None,
    ) -> ApprovalCandidate:
        saved = state.candidate
        inputs = inputs or self.providers.inputs(state.scope, state.proposal_id)
        # 유효한 결정을 이미 저장했다면 입력 기한이 지나도 발신 기한까지는 유효하다.
        approved = state.execution and state.execution.candidate == saved
        deadline = inputs.limits.dial_before
        if not approved:
            deadline = min(deadline, saved.view.approval.expires_at)
        inquiry_only = bool(
            approved and state.execution.decision.decision.option_id == "inquire_only"
        )
        fresh = await read_with_limit(
            self.providers.now,
            deadline,
            lambda: refresh_candidate(
                task=run.task,
                run_id=run.id,
                proposal_id=state.proposal_id,
                limits=inputs.limits,
                proposals=inputs.proposals,
                resources=inputs.resources,
                calendar=inputs.calendar,
                phone=inputs.phone,
                permissions=inputs.permissions,
                now=self.providers.now,
                selection=state.selection,
                options=("inquire_only",) if inquiry_only else saved.view.allowed_options,
                expected_refs=saved.target_refs,
                event_revision=saved.event_revision,
                alternative=saved.view.approval.allowed_windows[0] if saved.alternative else None,
            ),
            read_by=read_by,
        )
        if not saved.matches(fresh, inquiry_only=inquiry_only):
            raise StaleProblem
        return fresh

    async def _visible(
        self, run: Run, body: dict, *, read_by: float | None = None
    ) -> BookingApprovalView | None:
        state = run.check
        if not run.waiting or not run.approval:
            return None
        if run.approval.expires_at <= self.providers.now():
            await run.close_wait("expired")
            return None
        # 공개 중인 전이와 저장한 후보·알림이 전부 같아야 한다. 이전 메모리 값으로 대체하지 않는다.
        record = RunRecord.model_validate(body)
        record.validate_check()
        if (
            not record.waiting
            or record.check != state
            or record.approval != run.approval
            or record.view_version != run.view_version
        ):
            raise CheckCorrupt("공개할 대기의 저장 결과가 다릅니다.")
        try:
            self.providers.require_ready(state.scope, state.proposal_id)
            await self.verify_candidate(run, state, read_by=read_by)
        except StaleProblem as exc:
            if run.waiting and run.check is state and not run._submission:
                await run.close_wait(run.invalid_wait_reason(exc))
            return None
        except (ResourceReadError, TimeoutError, ConnectionError):
            if run.waiting and run.check is state and not run._submission:
                if run.approval.expires_at <= self.providers.now():
                    await run.close_wait("expired")
                    return None
                run._checking_wait = True
            raise
        if not run.waiting or run.check is not state:
            return None
        if run.approval.expires_at <= self.providers.now():
            await run.close_wait("expired")
            return None
        if await self.ledger.body(run.id) != body:
            if not run.waiting or run.check is not state:
                return None
            raise CheckCorrupt("조회 중에 대기가 변경되었습니다.")
        if not run.waiting or run.check is not state:
            return None
        run._checking_wait = False
        view = run.booking_view
        if view is None:
            if not run._submission:
                run._checking_wait = True
            raise ResourceReadError("unavailable")
        return view

    async def pending_views(self, scope: Scope) -> list[BookingApprovalView]:
        # 목록은 단일 서버에서 저장 확인을 마친 실행으로 한정한다. 복구 중인 행은 공개하지 않는다.
        for run_id in tuple(self._unverified):
            await self._check_quarantine(scope, run_id)
        visible = []
        read_by = read_deadline()
        for run in tuple(self.runs.values()):
            if not run.check or run.task.scope != scope:
                continue
            if run._submission:
                raise ResourceReadError("unavailable")
            if not (run.waiting and run.approval):
                if run.check_unavailable:
                    raise ResourceReadError("unavailable")
                if run.saving_approval:
                    # 쓰기 결과를 조회할 수 없으면 목록도 미확정이다.
                    await self.ledger.body(run.id)
                continue
            body = await self.ledger.body(run.id)
            if body is None:
                await run.retained()
                continue
            if view := await self._visible(run, body, read_by=read_by):
                visible.append((run, view))
        # 다른 실행을 기다리는 동안 취소·만료된 승인도 제거한다.
        return [view for run, view in visible if run.booking_view == view]

    async def pending(self, scope: Scope) -> list[BookingApproval]:
        return [v.approval for v in await self.pending_views(scope) if not requires_v2(v)]

    async def tools_for(self, run: Run, findings: CheckFindings, inputs: CheckInputs):
        state = run.check
        proposals = inputs.proposals
        basis = await read_with_limit(
            self.providers.now,
            inputs.limits.dial_before,
            lambda: proposals.inspect(state.scope, state.proposal_id),
        )
        if (
            basis_digest(basis, inputs.limits) != state.basis_digest
            or hashlib.sha256(basis.problem_ref.encode()).hexdigest() != state.problem_key
            or basis.hold_state not in ("clear", "accepted")
        ):
            raise StaleProblem
        if basis.hold_state == "clear":
            held = await proposals.hold(
                state.scope, state.proposal_id, basis.problem_ref, "accepted"
            )
            if held not in ("held", "already_held"):
                raise StaleProblem

        def remember(operation_id: UUID, candidate: ApprovalCandidate):
            if candidate.context.run_id != run.id or candidate.operation_id != operation_id:
                raise ValueError("같은 실행의 제안이 필요합니다.")

        return await build_check_tools(
            task=run.task,
            run_id=run.id,
            proposal_id=state.proposal_id,
            limits=inputs.limits,
            proposals=proposals,
            resources=inputs.resources,
            calendar=inputs.calendar,
            phone=inputs.phone,
            permissions=inputs.permissions,
            now=self.providers.now,
            record_candidate=remember,
            findings=findings,
            supports_v2=state.supports_v2,
            selection=state.selection,
            accepted_basis=basis.model_copy(update={"hold_state": "clear"}),
        )
