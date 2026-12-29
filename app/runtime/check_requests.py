"""제안 확인 전용 접수. 한 프로세스의 실행 목록과 영속 접수 기록을 연결한다."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary, WeakValueDictionary

from langchain_core.language_models import BaseChatModel
from psycopg import OperationalError

from app.contracts import (
    BookingApproval,
    BookingApprovalView,
    BookingDecision,
    ProposalCheck,
    Scope,
)
from app.contracts.booking import DisclosurePermission, TargetRefs
from app.contracts.interfaces import (
    BookingCalendar,
    BookingPhone,
    BookingResources,
    ProposalSupport,
)
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalEvidence, StaleProblem
from app.core.config import RUNTIME_RETENTION_MINUTES
from app.core.run_access import AccessRevoked, AccessUnavailable, current_access

from .check_decision import DecisionSubmission
from .check_execution import ExecutionProviders
from .check_rechecks import CheckRechecks
from .check_registry import ProposalKey, ProposalRegistry
from .check_selection import basis_digest
from .check_state import CheckReason, CheckState, ClosedCheck, requires_v2
from .check_store import CheckConflict, CheckCorrupt, CheckStore
from .check_tools import CheckFindings, build_check_tools, check_deadline, refresh_candidate
from .checkpoint import Storage
from .checks import (
    READ_TIMEOUT_SECONDS,
    ApprovalCandidate,
    CheckContext,
    CheckLimits,
    ProposalNotRegistered,
    read_deadline,
    read_with_limit,
)
from .demo import DemoModel
from .executor import TRANSPORT_ERRORS
from .graph import AgentRuntime
from .proposal_source import StoredProposalSource
from .runs import Run, RunRecord, RunView, resume_proposal, run_capacity
from .state import Mode

if TYPE_CHECKING:
    from .check_delivery import DeliveryProviders

RECHECK_SECONDS = 2
MAX_PENDING_HOLDS = 8
MAX_LIST_READS = 4
MAX_USER_LIST_READS = 2

type _ListKey = tuple[Scope, UUID, UUID, int]


@dataclass(frozen=True)
class _ListRead:
    order: int
    task: asyncio.Task[ApprovalCandidate]


@dataclass(frozen=True, kw_only=True)
class CheckInputs:
    """인증된 소유자와 제안에 대해 서버가 허용한 제공자와 조회 범위."""

    proposals: ProposalSupport
    resources: BookingResources
    calendar: BookingCalendar
    phone: BookingPhone
    permissions: Callable[[], tuple[DisclosurePermission, ...]]
    limits: CheckLimits
    current: Callable[[], Awaitable[bool]] | None = None
    inquiry_target: Callable[[CheckContext], TargetRefs | None] | None = None
    # 문의와 확정을 모두 지원하면 모델의 선택과 무관하게 사용자에게 두 선택을 함께 보여 준다.
    offer_both: bool = False

    def __post_init__(self):
        # 원인 대조는 실행의 한도 비교보다 먼저 이뤄질 수 있다.
        if (
            isinstance(self.proposals, StoredProposalSource)
            and self.proposals.limits != self.limits
        ):
            raise ValueError("저장된 제안과 실행의 조회 한도가 다릅니다.")


@dataclass(frozen=True, kw_only=True)
class CheckProviders:
    inputs: Callable[[Scope, UUID], CheckInputs]
    now: Callable[[], datetime]
    mock_model: Callable[[], BaseChatModel] | None = None
    model_mode: Mode = "mock"
    execution: ExecutionProviders | None = None
    delivery: "DeliveryProviders | None" = None
    load: Callable[[Scope, UUID], Awaitable[CheckInputs]] | None = None
    register: Callable[[Scope, UUID, CheckInputs, bool], None] | None = None

    async def prepared(
        self,
        owner: Scope,
        proposal_id: UUID,
        *,
        restoring: bool,
        read_by: float | None = None,
        slot: AbstractAsyncContextManager[None] | None = None,
    ) -> CheckInputs:
        """원본 조회만 제한한다. 늦게 돌아온 응답으로 입력을 등록하거나 교체하지 않는다."""
        try:
            return self.inputs(owner, proposal_id)
        except ProposalNotRegistered:
            if self.load is None or self.register is None:
                raise

        async def load():
            async with slot if slot is not None else nullcontext():
                return await self.load(owner, proposal_id)

        try:
            inputs = await read_with_limit(
                self.now,
                self.now() + timedelta(seconds=READ_TIMEOUT_SECONDS),
                load,
                read_by=read_by,
                preapproval=not restoring,
            )
            # 대기 목록과 실행 복구가 동시에 읽은 경우 먼저 등록한 입력만 유지한다.
            try:
                return self.inputs(owner, proposal_id)
            except ProposalNotRegistered:
                if restoring:
                    self.register(owner, proposal_id, inputs, True)
                return inputs
        except ResourceReadError:
            if restoring:
                # 일시적인 조회 장애나 등록 공간 부족으로 접수된 작업을 폐기하지 않는다.
                raise ProposalNotRegistered from None
            raise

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
        self._reserved_holds: set[UUID] = set()
        self._holds: dict[UUID, asyncio.Task] = {}
        self._closing = False
        self._shutdown = asyncio.Event()
        self._unverified: dict[UUID, Scope] = {}
        # 기존 registry.lookup 주입 방식과 별도의 사용자 정의 조회 함수를 모두 허용한다.
        source = getattr(providers.inputs, "__self__", None)
        self.registry = source if isinstance(source, ProposalRegistry) else None
        self._list_slots = asyncio.Semaphore(MAX_LIST_READS)
        self._user_slots: WeakValueDictionary[UUID, asyncio.Semaphore] = WeakValueDictionary()
        self._list_reads: dict[_ListKey, _ListRead] = {}
        self._inflight: set[_ListKey] = set()
        self._read_order = count(1)
        self._applied: WeakKeyDictionary[Run, int] = WeakKeyDictionary()

    def start(self) -> None:
        if self.registry:
            self.registry.start(self._proposal_snapshot)
        self.rechecks.start()
        if self.delivery:
            self.delivery.start()

    def _proposal_snapshot(self) -> tuple[datetime, set[ProposalKey]]:
        now = self.providers.now()
        protected = self.rechecks.retained_proposals(now)
        protected.update((s.scope, s.proposal_id) for s in self._pending.values())
        # 질문·승인 대기와 저장 응답을 대조 중인 결정도 실행 목록에 남는다.
        protected.update(
            (run.check.scope, run.check.proposal_id)
            for run in self.runs.values()
            if run.check and not run.expired
        )
        return now, protected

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
        if self.registry:
            self.registry.stop(self._proposal_snapshot)
        # 중단된 호출의 적용 여부는 다음 기동에서 원본으로만 판단한다.
        for hold in tuple(self._holds.values()):
            hold.cancel()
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

    def _hold_full(self) -> bool:
        # 최초 저장 대기 → 보류 전송 준비 → 실제 요청으로 자리를 넘긴다.
        return (
            len(self._pending) + len(self._reserved_holds) + len(self._holds) >= MAX_PENDING_HOLDS
        )

    def _accept_until(self, scope: Scope, proposal_id: UUID, inputs: CheckInputs) -> datetime:
        if self.registry and self.providers.load is None:
            return self.registry.accept_until(scope, proposal_id)
        return inputs.limits.dial_before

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
            if self._hold_full():
                raise ResourceReadError("unavailable")
        # 제공자를 기다리는 사이 다른 기기가 이 제안을 접수하거나 보류할 수 있다.
        try:
            read_by = read_deadline()
            inputs = await self.providers.prepared(
                scope, proposal_id, restoring=False, read_by=read_by
            )
            self.providers.require_ready(scope, proposal_id)
            until = self._accept_until(scope, proposal_id, inputs)
            if self.providers.now() >= until:
                raise StaleProblem

            async def inspect():
                # 새 접수 직전에만 원본을 검사한다. 이미 접수된 요청은 기존 실행을 돌려준다.
                if inputs.current is not None and not await inputs.current():
                    raise StaleProblem
                return await inputs.proposals.inspect(scope, proposal_id)

            basis = await read_with_limit(
                self.providers.now,
                until,
                inspect,
                read_by=read_by,
                preapproval=True,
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
                if now >= until:
                    raise StaleProblem
                if not basis.can_start(now):
                    raise ResourceReadError("incomplete")
                state = CheckState(
                    access=current_access(),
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
                    hold_ready=True,
                )
                run = Run.from_proposal(state, self, log_key_id, usage_key_id)
                return await self._reserve(run, state, basis, inputs)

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

    async def _reserve(
        self, run: Run, state: CheckState, basis: ProposalEvidence, inputs: CheckInputs
    ) -> UUID:
        key = state.scope, state.proposal_id, state.request_id
        record = run._recovery_record().model_dump(mode="json")
        until = max(basis.reference_until, basis.proposal.expires_at, basis.reoffer_until)
        await self.expire_decisions()
        # 마지막 대기 중 기한이 지나 회수된 입력으로 새 접수를 만들지 않는다.
        if self.providers.now() >= self._accept_until(state.scope, state.proposal_id, inputs):
            raise StaleProblem
        self.providers.require_ready(state.scope, state.proposal_id)
        if self._hold_full():
            raise ResourceReadError("unavailable")
        self.room(self.runs, self.pending_count)
        slot = run_capacity().reserve()
        uncertain = False
        try:
            # 먼저 대기 목록에 올리면 등록부가 신규 접수를 복원 대상으로 오인한다.
            if self.providers.register:
                self.providers.register(state.scope, state.proposal_id, inputs, False)
            self._pending[run.id] = state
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
                self._pending.pop(run.id, None)
            if slot is not None:
                run_capacity().release(slot)

    def _publish(self, run: Run, slot: asyncio.Event):
        self.runs[run.id] = run
        self._reserved_holds.add(run.id)
        run._launch(slot=slot)
        # 원본 등록 실패 등으로 보류 단계에 도달하지 못해도 예약을 돌려준다.
        run.worker.add_done_callback(lambda _: self._reserved_holds.discard(run.id))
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
        if run._access_hold:
            if current_access() != run.access or not await resume_proposal(run):
                raise ResourceReadError("unavailable")
            # 복원 중 실행 표식이 소진되어 버전이 바뀔 수 있다.
            body = await self.ledger.body(run_id)
            if not body or "closed_check" in body:
                raise ResourceReadError("unavailable")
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
        listing: _ListKey | None = None,
    ) -> ApprovalCandidate:
        @asynccontextmanager
        async def list_slot():
            # 바깥의 제한 시간이 끝나도 실제 읽기가 끝나기 전까지 키와 자리를 유지한다.
            assert listing is not None
            self._inflight.add(listing)
            try:
                slots = self._user_slots.setdefault(
                    state.scope.user_id, asyncio.Semaphore(MAX_USER_LIST_READS)
                )
                async with slots, self._list_slots:
                    if not run.waiting or run.check is not state or run._submission:
                        raise ResourceReadError("unavailable")
                    self.providers.require_ready(state.scope, state.proposal_id)
                    yield
            finally:
                self._inflight.remove(listing)

        saved = state.candidate
        if read_by is None:
            read_by = read_deadline()
        inputs = inputs or await self.providers.prepared(
            state.scope,
            state.proposal_id,
            restoring=True,
            read_by=read_by,
            slot=list_slot() if listing else None,
        )
        # 유효한 결정을 이미 저장했다면 입력 기한이 지나도 발신 기한까지는 유효하다.
        approved = state.execution and state.execution.candidate == saved
        deadline = inputs.limits.dial_before
        if not approved:
            deadline = min(deadline, saved.view.approval.expires_at)
        inquiry_only = bool(
            approved and state.execution.decision.decision.option_id == "inquire_only"
        )

        def read():
            return refresh_candidate(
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
            )

        async def read_for_list():
            async with list_slot():
                return await read()

        fresh = await read_with_limit(
            self.providers.now,
            deadline,
            read_for_list if listing else read,
            read_by=read_by,
        )
        if not saved.matches(fresh, inquiry_only=inquiry_only):
            raise StaleProblem
        return fresh

    @staticmethod
    def _validate_wait(run: Run, body: dict) -> None:
        # 공개 중인 전이와 저장한 후보·알림이 전부 같아야 한다. 이전 메모리 값으로 대체하지 않는다.
        record = RunRecord.model_validate(body)
        record.validate_check()
        if (
            not record.waiting
            or record.check != run.check
            or record.approval != run.approval
            or record.view_version != run.view_version
        ):
            raise CheckCorrupt("공개할 대기의 저장 결과가 다릅니다.")

    def invalidate_wait_reads(self, run: Run) -> None:
        # 결정 검증이 실패해 같은 승인으로 돌아와도 제출 전 조회로 다시 공개하지 않는다.
        self._applied[run] = next(self._read_order)
        run._checking_wait = True

    def _list_read(self, run: Run, read_by: float) -> _ListRead:
        key = run.task.scope, run.id, run.approval.approval_id, run.view_version
        current = self._list_reads.get(key)
        if current and not current.task.done():
            return current
        if key in self._inflight:
            # 취소에 응하지 않은 읽기의 결과를 기다리거나 같은 원본을 다시 요청하지 않는다.
            raise ResourceReadError("unavailable")

        def forget(done):
            if self._list_reads.get(key) is reading:
                del self._list_reads[key]

        task = self._track(self.verify_candidate(run, run.check, read_by=read_by, listing=key))
        reading = _ListRead(next(self._read_order), task)
        self._list_reads[key] = reading
        task.add_done_callback(forget)
        return reading

    @staticmethod
    async def _close_wait(run: Run, reason: CheckReason) -> None:
        await run.close_wait(reason)
        if run.check_unavailable:
            # 종료 저장이 재시도 중이면 빈 승인 목록으로 응답할 수 없다.
            raise ResourceReadError("unavailable")

    async def _visible(
        self, run: Run, body: dict, *, reading: _ListRead | None = None
    ) -> BookingApprovalView | None:
        state = run.check
        if run._access_hold or not run.waiting or not run.approval:
            return None
        if run.id in self.ledger.quarantined:
            raise ResourceReadError("unavailable")
        if run.approval.expires_at <= self.providers.now():
            await self._close_wait(run, "expired")
            return None
        order = reading.order if reading else next(self._read_order)

        def current() -> bool:
            return (
                run.waiting
                and run.check is state
                and not run._submission
                and run.id not in self.ledger.quarantined
                and order >= self._applied.get(run, 0)
            )

        try:
            self.providers.require_ready(state.scope, state.proposal_id)
            if reading is None:
                self._validate_wait(run, body)
                await self.verify_candidate(run, state)
            else:
                if not reading.task.done() or reading.task.cancelled():
                    raise ResourceReadError("unavailable")
                reading.task.result()
            if not run.waiting or run.check is not state:
                return None
            if run.approval.expires_at <= self.providers.now():
                await self._close_wait(run, "expired")
                return None
            if await self.ledger.body(run.id) != body:
                if not run.waiting or run.check is not state:
                    return None
                raise CheckCorrupt("조회 중에 대기가 변경되었습니다.")
        except StaleProblem as exc:
            if not current():
                raise ResourceReadError("unavailable") from None
            await self._close_wait(run, run.invalid_wait_reason(exc))
            return None
        except (ResourceReadError, CheckCorrupt, *TRANSPORT_ERRORS):
            if current():
                self._applied[run] = order
                if run.approval.expires_at <= self.providers.now():
                    await self._close_wait(run, "expired")
                    return None
                run._checking_wait = True
            raise
        if not run.waiting or run.check is not state:
            return None
        # 같은 표시 버전이라도 이미 반영한 최신 검증의 성공·실패를 뒤집지 않는다.
        if current():
            self._applied[run] = order
            run._checking_wait = False
        view = run.booking_view
        if view is None or run.id in self.ledger.quarantined:
            if current():
                run._checking_wait = True
            raise ResourceReadError("unavailable")
        return view

    def _listed_wait(self, run: Run) -> bool:
        # 취소나 결정 저장 도중에는 완료된 것으로 간주해 목록에서 조용히 빼지 않는다.
        waiting = bool(run.waiting and run.approval)
        if (
            run.id in self.ledger.quarantined
            or run._submission
            or (not waiting and run.check_unavailable)
        ):
            raise ResourceReadError("unavailable")
        return waiting

    async def pending_views(self, scope: Scope) -> list[BookingApprovalView]:
        # 목록은 단일 서버에서 저장 확인을 마친 실행으로 한정한다. 복구 중인 행은 공개하지 않는다.
        for run_id in tuple(self._unverified):
            await self._check_quarantine(scope, run_id)
        reads = []
        read_by = read_deadline()
        for run in tuple(self.runs.values()):
            if not run.check or run.task.scope != scope:
                continue
            # 구독 행이 없는 서버의 알림 처리에는 활성 여부만 적용한다.
            if current_access() is not None and run.access != current_access():
                continue
            if run._access_hold:
                if not await resume_proposal(run):
                    continue
            elif run.access:
                try:
                    await run.authorize()
                except (AccessRevoked, AccessUnavailable):
                    # 원 자격을 확인할 수 없는 카드만 제외한다. 다른 자격으로 대체하지 않는다.
                    continue
            if not self._listed_wait(run):
                if run.saving_approval:
                    # 쓰기 결과를 조회할 수 없으면 목록도 미확정이다.
                    await self.ledger.body(run.id)
                continue
            body = await self.ledger.body(run.id)
            if body is None:
                await run.retained()
                continue
            if not self._listed_wait(run):
                continue
            if run.approval.expires_at <= self.providers.now():
                await self._close_wait(run, "expired")
                continue
            self._validate_wait(run, body)
            reads.append((run, run.check, body, self._list_read(run, read_by)))

        # 원본 조회만 병렬로 진행한다. 저장본 대조와 만료·폐기 처리는 순서대로 한다.
        if reads:
            # 이 요청의 종료가 같은 조회를 기다리는 다른 기기까지 취소하지 않는다.
            await asyncio.wait(
                [reading.task for *_, reading in reads],
                timeout=max(0, read_by - asyncio.get_running_loop().time()),
            )
        visible = []
        for run, state, body, reading in reads:
            if not self._listed_wait(run):
                continue
            if run.check is not state:
                raise ResourceReadError("unavailable")
            if view := await self._visible(run, body, reading=reading):
                visible.append((run, state, view))

        # 뒤 항목의 저장본을 기다리다 만료된 경우도 종료 기록부터 확인한다.
        for run, state, view in visible:
            if (
                self._listed_wait(run)
                and run.check is state
                and view.approval.expires_at <= self.providers.now()
            ):
                await self._close_wait(run, "expired")

        # 이후에는 양보하지 않는다. 격리·검증 보류가 생겼다면 일부 승인만 내보내지 않는다.
        if scope in self._unverified.values():
            raise ResourceReadError("unavailable")
        for run in self.runs.values():
            if (
                run.check
                and run.task.scope == scope
                and not run._access_hold
                and (current_access() is None or current_access() == run.access)
                and run.check_unavailable
            ):
                raise ResourceReadError("unavailable")
        result = []
        for run, state, view in visible:
            if not self._listed_wait(run) or run.expired:
                continue
            if (
                run.check is not state
                or run.view_version != view.view_version
                or run.booking_view != view
            ):
                raise ResourceReadError("unavailable")
            result.append(view)
        return result

    async def pending(self, scope: Scope) -> list[BookingApproval]:
        return [v.approval for v in await self.pending_views(scope) if not requires_v2(v)]

    async def _start_hold(
        self, run: Run, inputs: CheckInputs, basis: ProposalEvidence, until: datetime
    ) -> bool:
        """최초 접수에서만 보류를 요청한다. 응답을 잃으면 같은 문제의 상태만 읽는다."""
        if run.id not in self._reserved_holds:
            # 재기동으로 예약을 잃었으면 표식을 쓰기 전에 먼저 자리를 확보한다.
            if self._hold_full():
                return False
            self._reserved_holds.add(run.id)
        record = run._recovery_record()
        record.check = run.check.model_copy(update={"hold_ready": False, "hold_pending": True})
        await run._save(record)
        state = run.check
        remaining = (until - self.providers.now()).total_seconds()
        if self._closing or run.suspending or not state.hold_pending or remaining <= 0:
            return False

        def done(task: asyncio.Task):
            self._holds.pop(state.run_id, None)
            if not task.cancelled():
                task.exception()

        task = asyncio.create_task(
            inputs.proposals.hold(state.scope, state.proposal_id, basis.problem_ref, "accepted")
        )
        self._reserved_holds.remove(run.id)
        self._holds[state.run_id] = task
        task.add_done_callback(done)
        # 순수 조회와 달리 기다리는 시간만 제한하고 이미 전달한 쓰기는 취소하지 않는다.
        finished, _ = await asyncio.wait({task}, timeout=min(RECHECK_SECONDS, remaining))
        if not finished or task.cancelled():
            return False
        try:
            status = task.result()
        except TRANSPORT_ERRORS:
            return False
        except ResourceReadError as exc:
            if exc.code in ("revoked", "not_found"):
                raise
            return False
        if status not in ("held", "already_held"):
            raise StaleProblem
        return True

    async def retained_until(self, run: Run, until: datetime) -> datetime | None:
        """실행 자리를 반환한 채 원래 확인 기한 안에서 저장 기한만 다시 읽는다."""
        now = self.providers.now
        while not (
            self._closing or run.suspending or run.expired or run._cancellation or run._ending
        ):
            if now() >= until:
                await run.expire_unsent()
                return None
            try:
                expiry = await read_with_limit(
                    now, until, lambda: self.ledger.expires_at(run.id), preapproval=True
                )
                return min(until, expiry)
            except CheckConflict:
                if await run.retained() is False:
                    return None
                raise
            except (OperationalError, ResourceReadError, *TRANSPORT_ERRORS):
                await asyncio.sleep(min(RECHECK_SECONDS, max(0, (until - now()).total_seconds())))
        return None

    async def _held_basis(self, run: Run, inputs: CheckInputs) -> ProposalEvidence | None:
        state = run.check
        now = self.providers.now
        until = inputs.limits.dial_before
        if state.check_until:
            until = min(until, state.check_until)
        reconciling = False
        while not (
            self._closing or run.suspending or run.expired or run._cancellation or run._ending
        ):
            if now() >= until:
                await run.expire_unsent()
                return None
            # 구버전 최초 접수에는 전송 표식이 없다. clear여도 이전 요청의 반영만 기다린다.
            may_have_sent = state.hold_pending or (state.version == 1 and not state.hold_ready)
            try:
                basis = await read_with_limit(
                    now,
                    until,
                    lambda: inputs.proposals.inspect(state.scope, state.proposal_id),
                    preapproval=True,
                )
            except (ResourceReadError, *TRANSPORT_ERRORS) as exc:
                if not may_have_sent or (
                    isinstance(exc, ResourceReadError) and exc.code in ("revoked", "not_found")
                ):
                    raise
            else:
                if (
                    basis_digest(basis, inputs.limits) != state.basis_digest
                    or hashlib.sha256(basis.problem_ref.encode()).hexdigest() != state.problem_key
                ):
                    raise StaleProblem
                until = min(until, check_deadline(basis, inputs.limits))
                if basis.hold_state == "accepted":
                    break
                if state.hold_ready and basis.hold_state == "clear":
                    if await self._start_hold(run, inputs, basis, until):
                        break
                    state = run.check
                elif not may_have_sent:
                    raise StaleProblem

            if not reconciling:
                # 표식 저장 응답까지 잃었다면 저장 확인 중에 이미 자리를 반환했을 수 있다.
                reconciling = True
                if run._slot is not None:
                    run._release(run._slot)
                until = await self.retained_until(run, until)
                if until is None:
                    return None
                # 응답이 늦어도 이미 반영됐을 수 있다. 첫 대조는 바로 진행한다.
                continue
            await asyncio.sleep(min(RECHECK_SECONDS, max(0, (until - now()).total_seconds())))
        else:
            return None

        return basis if await run.resume_check_before(until) else None

    async def tools_for(self, run: Run, findings: CheckFindings, inputs: CheckInputs):
        try:
            basis = await self._held_basis(run, inputs)
        finally:
            # 원본으로 보류가 확인됐거나 더는 진행할 수 없다. 늦은 응답 대기만 정리한다.
            # 취소 성공 여부로 보류 상태를 판단하거나 요청을 다시 보내지 않는다.
            self._reserved_holds.discard(run.id)
            task = self._holds.get(run.id)
            if task and not task.done() and not task.cancelling():
                task.cancel()
        state = run.check
        if basis is None or state is None:
            return None
        # 최초 보류를 직접 마친 실행만 허용한다. 복원·보류 대조·질문·폐기 후에는 다시 주지 않는다.
        inquiry_target = None
        if (
            inputs.inquiry_target
            and not run.restored
            and run.mode != "mock"
            and (run.routes.automatic or inputs.offer_both)
            and state.supports_v2
            and state.hold_pending
            and basis.hold_state == "clear"
            and not state.discards
            and not state.execution
            and self.registry
            and self.registry.lookup(state.scope, state.proposal_id) is inputs
        ):
            inquiry_target = inputs.inquiry_target

        def remember(operation_id: UUID, candidate: ApprovalCandidate):
            if candidate.context.run_id != run.id or candidate.operation_id != operation_id:
                raise ValueError("같은 실행의 제안이 필요합니다.")

        return await build_check_tools(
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
            record_candidate=remember,
            findings=findings,
            supports_v2=state.supports_v2,
            selection=state.selection,
            inquiry_target=inquiry_target,
            offer_both=inputs.offer_both,
            accepted_basis=basis.model_copy(update={"hold_state": "clear"}),
        )
