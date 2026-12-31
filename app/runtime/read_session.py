"""원 Runtime이 명시적인 사용자 정정을 받는 단일 이벤트 루프용 조회 세션."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from time import monotonic
from uuid import UUID, uuid4

from langchain_core.language_models import BaseChatModel

from app.contracts import (
    AgentEvent,
    AgentEventType,
    Clarification,
    ClarificationAnswer,
    Scope,
    Task,
    TaskResult,
    TaskSource,
    TaskStatus,
    ToolOutcome,
)
from app.contracts.interfaces import ToolSpec
from app.core.config import CLARIFICATION_TTL, MAX_MODEL_CALLS, MAX_TOOL_CALLS, ModelRoutes
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaManager, QuotaSubject

from .read_limits import ReadBudget, ReadLimits
from .read_loop import PendingRead, ReadReport, _prepare_request, _RequestAgent, _run_request
from .read_plan import Coverage, ReadOption
from .read_review import ReadCause, ReplanReview
from .trace import EventHandler, RunTrace


@dataclass(frozen=True)
class ReadGrant:
    """서버가 확인한 소유 범위, 원 자격의 참조와 제한 순번. 자격 자체는 담지 않는다."""

    scope: Scope
    credential_id: UUID
    revision: int

    def __post_init__(self):
        if (
            not isinstance(self.scope, Scope)
            or not isinstance(self.credential_id, UUID)
            or type(self.revision) is not int
            or self.revision < 0
        ):
            raise ValueError("원 자격과 제한 순번을 확인하세요.")


@dataclass(frozen=True)
class ReadTarget:
    task_id: UUID
    run_id: UUID
    goal_version: int
    replaces: UUID | None = None
    input_version: int = 1
    question_id: UUID | None = None

    def __post_init__(self):
        if any(type(v) is not int or v < 1 for v in (self.goal_version, self.input_version)):
            raise ValueError("목표와 입력 버전을 확인하세요.")


@dataclass(frozen=True)
class ReadCatalog:
    options: Sequence[ReadOption]
    tools: Sequence[ToolSpec]
    coverage: Coverage


@dataclass(frozen=True)
class _Edit:
    previous: ReadTarget
    accepted: ReadTarget
    original: Task = field(repr=False)
    successor: Task = field(repr=False)


@dataclass
class _Run:
    target: ReadTarget
    agent: _RequestAgent
    trace: RunTrace | None = None
    pending: PendingRead | None = None
    closed: bool = False
    uncertain: bool = False
    active_reads: set[int] = field(default_factory=set)
    finished: TaskResult | None = None


class _LinkedQuota:
    """예약·시작의 실행 한도만 최초 실행에 연결한다. 시도와 사용량 집계는 각 Run에 남는다."""

    def __init__(self, owner: QuotaManager, root: UUID, current: UUID):
        self.owner, self.root, self.current = owner, root, current

    def _bucket(self, run_id: UUID) -> UUID:
        if run_id != self.current:
            raise ValueError("다른 실행의 예산을 사용할 수 없습니다.")
        return self.root

    async def reserve(self, subject, *, run_id, **kwargs):
        return await self.owner.reserve(subject, run_id=self._bucket(run_id), **kwargs)

    async def start(self, previous, subject, *, run_id, **kwargs):
        return await self.owner.start(previous, subject, run_id=self._bucket(run_id), **kwargs)

    def __getattr__(self, name):
        return getattr(self.owner, name)


class ReadSession:
    """서버 내부에서만 사용한다. 명령을 접수한 루프가 교체와 질문 소비를 직렬화한다."""

    def __init__(
        self,
        task: Task,
        model: BaseChatModel,
        *,
        catalog: Callable[[Task], ReadCatalog],
        authorize: Callable[[Task], ReadGrant | None],
        on_event: EventHandler | None = None,
        routes: ModelRoutes | None = None,
        limits: ReadLimits = ReadLimits(),
        max_model_calls: int = MAX_MODEL_CALLS,
        max_tool_calls: int = MAX_TOOL_CALLS,
        quotas: QuotaManager | None = None,
        quota_subject: QuotaSubject | None = None,
        usage_ledger: UsageLedger | None = None,
    ):
        self._loop = asyncio.get_running_loop()
        task = task.model_copy(deep=True)
        grant = authorize(task.model_copy(deep=True))
        if (
            task.source != TaskSource.USER
            or not isinstance(grant, ReadGrant)
            or grant.scope != task.scope
        ):
            raise ValueError("직접 요청의 조회 권한을 확인할 수 없습니다.")
        self._grant, self._authorize = grant, authorize
        self._model, self._catalog, self._routes = model, catalog, routes
        self._events = on_event
        self._quotas, self._subject = quotas or QuotaManager(), quota_subject
        key = quota_subject.id if quota_subject and quota_subject.kind == "key" else None
        if (usage_ledger is None) != (key is None):
            raise ValueError("키별 사용량 원장과 한도 대상을 함께 확인하세요.")
        self._meter = (usage_ledger, key) if key is not None else None
        self._models, self._tools = max_model_calls, max_tool_calls
        self._replans, self._wait = 0, 0.0
        now = datetime.now(UTC)
        self._limits = replace(limits, deadline=limits.deadline or now + CLARIFICATION_TTL)
        self._end = monotonic() + (self._limits.deadline - now).total_seconds()
        self._edits: dict[UUID, _Edit] = {}
        self._active: asyncio.Task | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._current = self._prepare(task, 1)
        self._root = self._current.target.run_id
        self._driver = self._loop.create_task(self._drive(self._current))

    def _authorized(self, task: Task) -> bool:
        try:
            return (
                task.scope == self._grant.scope
                and self._authorize(task.model_copy(deep=True)) == self._grant
            )
        except Exception:
            return False

    def _prepare(self, task: Task, version: int, replaces: UUID | None = None) -> _Run:
        if not self._authorized(task):
            raise ValueError("조회 권한이 바뀌었습니다.")
        catalog = self._catalog(task.model_copy(deep=True))
        agent = _prepare_request(
            task,
            self._model,
            tools=catalog.tools,
            options=catalog.options,
            coverage=catalog.coverage,
            routes=self._routes,
            max_model_calls=self._models,
            max_tool_calls=self._tools,
            limits=self._limits,
        )
        if not agent._current(task) or not self._authorized(task):
            raise ValueError("조회 등록 또는 권한이 바뀌었습니다.")
        return _Run(ReadTarget(task.task_id, uuid4(), version, replaces), agent)

    def _live(self, run: _Run) -> bool:
        return self._current is run and self._authorized(run.agent.original_task)

    def _check(self) -> _Run:
        run = self._current
        if asyncio.get_running_loop() is not self._loop or not self._authorized(
            run.agent.original_task
        ):
            raise ValueError("원 실행의 권한을 확인할 수 없습니다.")
        return run

    @property
    def target(self) -> ReadTarget:
        return self._check().target

    @property
    def question(self) -> Clarification | None:
        run = self._check()
        if not run.pending:
            return None
        self._require_open(run, run.target)
        return run.pending.question

    def _require_open(self, run: _Run, target: ReadTarget):
        if (
            not self._live(run)
            or run.closed
            or run.target != target
            or not run.agent.accepts_edit()
            or datetime.now(UTC) >= self._limits.deadline
            or monotonic() >= self._end
            or (run.pending and datetime.now(UTC) >= run.pending.question.expires_at)
            or (run.trace and (run.trace.suspended or run.trace.stop_requested.is_set()))
            or (self._active and self._active.done())
        ):
            raise ValueError("수정할 수 있는 현재 실행이 아닙니다.")

    def replace(self, target: ReadTarget, *, command_id: UUID, goal: str) -> ReadTarget:
        """정정 명령 하나를 소비한다. 실행 중인 이전 작업의 정리는 별도로 끝까지 기다린다."""
        run = self._check()
        if (
            not isinstance(target, ReadTarget)
            or not isinstance(command_id, UUID)
            or not isinstance(goal, str)
            or not goal.strip()
        ):
            raise ValueError("수정 명령과 완성된 목표가 필요합니다.")
        goal = goal.strip()
        if receipt := self._edits.get(command_id):
            if (
                receipt.previous != target
                or receipt.successor.goal != goal
                or not self._authorized(receipt.original)
                or not self._authorized(receipt.successor)
                or monotonic() >= self._end
                or datetime.now(UTC) >= self._limits.deadline
            ):
                raise ValueError("원 수정 명령과 일치하지 않습니다.")
            return receipt.accepted
        self._require_open(run, target)
        original = run.agent.original_task
        if goal == original.goal.strip() or run.uncertain or run.agent.unconfirmed:
            raise ValueError("기존 목표 또는 미확인 결과를 먼저 확인하세요.")
        task = Task(
            task_id=uuid4(),
            scope=original.scope,
            source=original.source,
            goal=goal,
            constraints=original.constraints,
        )
        successor = self._prepare(task, target.goal_version + 1, target.run_id)
        # 등록 검사가 실패하면 원 질문과 기한을 그대로 둔다. 첫 await 전에 한 번만 교체한다.
        self._require_open(run, target)
        self._edits[command_id] = _Edit(
            target, successor.target, original, successor.agent.original_task
        )
        self._current = successor
        self._interrupt(run)
        if self._driver.done():
            self._driver = self._loop.create_task(self._drive(run))
        return successor.target

    def _interrupt(self, run: _Run):
        if run.pending:
            run.pending.cancel()
            run.pending = None
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if run.trace:
            run.trace.stop_requested.set()
            # 일반 도구의 코루틴만 취소하면 내부 스레드가 남을 수 있다. 교체 시에는
            # 새 분기를 닫고 이미 시작한 일반 조회의 반환을 원 기한까지 기다린다.
            if run is not self._current and run.active_reads:
                return
            if self._active and not self._active.done():
                self._active.cancel()

    def cancel(self, target: ReadTarget):
        run = self._check()
        if run.target != target or run.closed:
            raise ValueError("종료할 수 있는 현재 실행이 아닙니다.")
        run.closed = True
        self._interrupt(run)
        if self._driver.done() and run.trace:
            run.trace.finish(cancelled=True)

    def _expire(self, run: _Run):
        if run is self._current and run.pending and not run.closed:
            run.closed = True
            self._interrupt(run)
            run.trace.finish(cancelled=True)

    async def answer(self, target: ReadTarget, answer: ClarificationAnswer) -> ReadReport:
        run = self._check()
        self._require_open(run, target)
        if run.pending is None:
            raise ValueError("현재 열린 질문이 없습니다.")
        pending = run.pending
        pending.question.resolve(answer)
        self._timer.cancel()
        self._timer = None
        run.pending = None
        run.target = replace(target, question_id=None, input_version=target.input_version + 1)
        self._driver = self._loop.create_task(self._drive(run, (pending, answer)))
        return await self.wait()

    async def wait(self) -> ReadReport:
        """교체와 동시에 끝난 옛 응답은 반환하지 않는다. 연결 대기 취소로 실행을 취소하지 않는다."""
        while True:
            driver = self._driver
            report = await asyncio.shield(driver)
            if driver is self._driver:
                run = self._check()
                if report.review.action == "wait":
                    self._require_open(run, run.target)
                    if not run.pending:
                        raise ValueError("이미 닫힌 질문입니다.")
                if run.finished:
                    return run.agent.final_report(run.finished, run.trace)
                return report

    def _retire(self, run: _Run) -> ReadCause | None:
        """원 호출과 정산 대상은 그대로 둔다. 새 실행에는 남은 한도만 전달한다."""
        trace = run.trace
        if trace is None:
            return None
        run.closed = True
        trace.finish(cancelled=True)
        self._models -= trace.model_calls
        self._tools -= trace.tool_calls
        self._wait = trace.throttle_wait
        self._replans = run.agent.budget.replans
        if (
            run.uncertain
            or run.agent.unconfirmed
            or run.active_reads
            or trace.session is not None
            or trace.step_cleanup_failed
        ):
            return ReadCause.RESULT_UNKNOWN
        if self._models <= 0 or self._tools <= 0:
            return ReadCause.LIMIT
        return run.agent.budget.consumption_blocker(trace)

    def _record(self, run: _Run, event: AgentEvent):
        # 그래프에 결과가 반영되기 전, 완료 알림에서 들어오는 교체에도 같은 기준을 쓴다.
        if event.event_type == AgentEventType.TOOL_STARTED:
            spec = run.agent.specs.get(event.tool_name)
            if spec is None or spec.stepper is None:
                run.active_reads.add(event.call_index)
        elif event.event_type in (AgentEventType.TOOL_COMPLETED, AgentEventType.TOOL_FAILED):
            run.active_reads.discard(event.call_index)
        if event.event_type in (AgentEventType.TOOL_FAILED, AgentEventType.MODEL_FAILED) or (
            event.event_type == AgentEventType.TOOL_COMPLETED
            and event.tool_outcome == ToolOutcome.UNKNOWN
        ):
            run.uncertain = True
        if self._events:
            try:
                self._events(event)
            except Exception:
                # 구독자가 실패해도 다음 호출의 결과 불명은 계속 확인한다.
                self._events = None

    async def _drive(self, run: _Run, resume=None) -> ReadReport:
        while True:
            blocked = None
            if run is not self._current:
                blocked = self._retire(run)
                run, resume = self._current, None
            agent = run.agent
            task = agent.original_task
            if run.closed:
                raise asyncio.CancelledError
            if resume is None:
                if blocked:
                    run.closed = True
                trace = run.trace = RunTrace(
                    task.model_copy(deep=True),
                    lambda e, owner=run: self._record(owner, e),
                    run_id=run.target.run_id,
                )
                trace.usage.quotas = _LinkedQuota(self._quotas, self._root, trace.run_id)
                trace.usage.quota_subject = self._subject
                trace.usage.meter = self._meter
                trace.throttle_wait = self._wait
                budget = agent.budget = ReadBudget(
                    self._limits, trace, current=lambda owner=run: self._live(owner)
                )
                budget.end = min(budget.end, self._end)
                budget.replans = self._replans
                agent.max_model_calls, agent.max_tool_calls = self._models, self._tools
                if run is not self._current:
                    continue
                if blocked or not self._live(run):
                    run.closed = True
                    message = (
                        "이전 실행의 결과와 남은 한도를 확인하지 못해 조회를 시작하지 않았습니다."
                    )
                    trace.finish(failure=message)
                    return ReadReport(
                        TaskResult(task_id=task.task_id, status=TaskStatus.FAILED, message=message),
                        (),
                        review=ReplanReview(
                            "stop", None, blocker=blocked or ReadCause.SCOPE_CHANGED
                        ),
                    )
                if run.closed:
                    trace.finish(cancelled=True)
                    raise asyncio.CancelledError
                operation = _run_request(agent, trace, False)
            else:
                trace = run.trace
                pending, answer = resume
                operation = pending.answer(task, trace.run_id, answer)
            self._active = self._loop.create_task(operation)
            try:
                report = await self._active
            except asyncio.CancelledError:
                if run is self._current:
                    run.closed = True
                    trace.finish(cancelled=True)
                    raise
            except Exception:
                run.uncertain = True
                if run is self._current:
                    run.closed = True
                    trace.finish(failure="조회가 중단됐습니다.")
                    raise
            finally:
                self._active = None
            if run is not self._current:
                continue
            if run.closed:
                trace.finish(cancelled=True)
                raise asyncio.CancelledError
            if report.pending:
                run.pending = report.pending
                question = run.pending.question
                run.target = replace(
                    run.target,
                    question_id=question.question_id,
                    input_version=run.target.input_version + 1,
                )
                delay = min(
                    agent.budget.remaining(),
                    (question.expires_at - datetime.now(UTC)).total_seconds(),
                )
                self._timer = self._loop.call_later(delay, self._expire, run)
                return replace(report, pending=None)
            run.closed = True
            if report.result.status == TaskStatus.CANCELLED:
                trace.finish(cancelled=True)
                return report
            agent.finish(report.result, trace)
            run.finished = report.result
            return report
