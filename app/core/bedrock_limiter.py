"""공용 API의 모델 호출 수, 모델별 시작 간격과 429 대기를 관리한다."""

import asyncio
import os
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import get_ident

from .budget import BudgetExceeded
from .config import (
    BEDROCK_CONCURRENCY,
    BEDROCK_IDLE_RESET,
    BEDROCK_MIN_INTERVAL,
    BEDROCK_QUEUE_TIMEOUT,
    BEDROCK_THROTTLE_DELAYS,
)
from .llm_recovery import is_throttled as is_throttled
from .llm_recovery import retry_after as retry_after
from .model_queue import Allocation, Choice, FairQueue, Lane, Policy, Work
from .quota import QuotaSubject
from .worker import active_turn


class BedrockQueueTimeout(TimeoutError):
    """호출을 시작하기 전에 대기 한도를 초과했다."""


class EvidenceChanged(RuntimeError):
    """입력의 근거가 줄었다. 아직 보내지 않은 요청은 남은 근거로 다시 만들 수 있다."""


@dataclass
class RequestTiming:
    """같은 실행 안에서만 공유한다. 시간은 이벤트 루프의 단조 시계로 잰다."""

    observed: bool = False
    shared_wait: float = 0
    retry_wait: float = 0
    queue_wait: float = 0
    sdk_response: float = 0

    def record_wait(self, start: float, end: float, cooldown: float, retry: float) -> None:
        # 공용 대기와 겹치는 개별 대기는 제외한다. 남은 시간은 전송 순서·자리 대기다.
        shared_end = min(end, max(start, cooldown))
        retry_end = min(end, max(shared_end, retry))
        self.shared_wait += shared_end - start
        self.retry_wait += retry_end - shared_end
        self.queue_wait += end - retry_end


@dataclass
class WaitBudget:
    """한 모델 판단의 전송 전 대기만 누적한다. SDK 응답과 도구 실행 시간은 제외한다."""

    limit: float = BEDROCK_QUEUE_TIMEOUT
    waited: float = 0
    sent: int = 0
    retry_at: float = 0
    retry_jitter: float = 0
    before_send: Callable[[], None] | None = None
    verify_send: Callable[[], Awaitable[None]] | None = None
    # 요청을 준비한 뒤 여러 번 확인할 수 있다. 응답을 읽을 때는 호출하지 않는다.
    verify_input: Callable[[], Awaitable[None]] | None = None

    @property
    def remaining(self) -> float:
        return max(0, self.limit - self.waited)


_current: ContextVar[WaitBudget | None] = ContextVar("bedrock_wait", default=None)
_guards: ContextVar[tuple[Callable[[], None], ...]] = ContextVar("send_guards", default=())
_receiving: ContextVar[Callable | None] = ContextVar("openai_response", default=None)


async def track_http_response(response) -> None:
    """HTTPX는 응답 본문을 읽기 전, 자동으로 닫기 전에 이 훅을 부른다."""
    if receiving := _receiving.get():
        receiving(response)


async def verify_evidence(*, before_send: bool = False) -> None:
    """기억은 전송과 응답에서, 첨부 입력은 전송 직전까지 대조한다."""
    budget = _current.get()
    if budget and budget.verify_send:
        await budget.verify_send()
    if before_send and budget and budget.verify_input:
        await budget.verify_input()
    if before_send and (lease := active_turn.get()):
        await lease.check()


def on_owner_loop(check: Callable[[], None]) -> Callable[[], None]:
    """Bedrock SDK 스레드의 마지막 송신 검사도 원 이벤트 루프에서 실행한다."""
    loop = asyncio.get_running_loop()
    owner = get_ident()

    async def check_on_loop():
        check()

    def verify():
        if not loop.is_running():
            raise EvidenceChanged("원 실행을 확인할 수 없습니다.")
        if get_ident() == owner:
            check()
            return
        request = check_on_loop()
        try:
            pending = asyncio.run_coroutine_threadsafe(request, loop)
        except RuntimeError:
            request.close()
            raise EvidenceChanged("원 실행을 확인할 수 없습니다.") from None
        try:
            pending.result(timeout=60)
        except TimeoutError:
            pending.cancel()
            raise

    return verify


@contextmanager
def guard_sends(check: Callable[[], None]):
    """하위 판단이 독립적인 대기 한도를 열어도 상위 실행 조건을 함께 적용한다."""
    active = True

    def require_active() -> None:
        if not active:
            raise EvidenceChanged("상위 실행 구간이 끝났습니다.")
        check()

    token = _guards.set((*_guards.get(), on_owner_loop(require_active)))
    try:
        yield
    finally:
        active = False
        _guards.reset(token)


def check_before_send() -> None:
    """모델 준비·재시도·할당량 예약을 기다린 뒤에도 이 판단을 전송할 수 있는지 확인한다."""
    for guard in _guards.get():
        guard()
    budget = _current.get()
    if budget and budget.before_send:
        budget.before_send()


@contextmanager
def wait_scope(budget: WaitBudget | None = None):
    """LangChain이 만든 하위 태스크까지 같은 판단의 전송 순서와 대기 한도를 전달한다."""
    budget = budget or WaitBudget()
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)


async def defer_retry(
    delay: float, *, jitter: float = 0, fallback: Callable[[float], Awaitable[None]]
) -> None:
    """전송 시각만 예약한다. 공용 제한기를 거치지 않는 모델만 직접 기다린다."""
    budget = _current.get()
    if budget is not None:
        if delay + jitter >= budget.remaining:
            raise BedrockQueueTimeout
        if budget.sent:
            budget.retry_at = asyncio.get_running_loop().time() + delay
            budget.retry_jitter = jitter
            return
    await fallback(delay + jitter)
    if budget is not None:
        budget.waited += delay + jitter


@dataclass
class _Model:
    next_start: float = 0
    cooldown_until: float = 0
    failures: int = 0
    last_finish: float | None = None
    active: int = 0

    def start(self, now: float, interval: float) -> None:
        if (
            not self.active
            and self.last_finish is not None
            and now - self.last_finish >= BEDROCK_IDLE_RESET
        ):
            self.failures = 0
        self.active += 1
        self.next_start = now + interval

    def finish(self, started: float, error: BaseException | None, *, completed: bool) -> None:
        self.active -= 1
        self.last_finish = asyncio.get_running_loop().time()
        if is_throttled(error):
            # 대기가 시작되기 전에 함께 보낸 요청들은 한 번만 단계를 올린다.
            if started >= self.cooldown_until:
                step = min(self.failures, len(BEDROCK_THROTTLE_DELAYS) - 1)
                self.cooldown_until = self.last_finish + BEDROCK_THROTTLE_DELAYS[step]
                self.failures += 1
            # 늦게 도착한 거절도 제공자가 명시한 최소 대기 시각은 지킨다.
            if after := retry_after(error):
                self.cooldown_until = max(self.cooldown_until, self.last_finish + after)
        elif completed and error is None and started >= self.cooldown_until:
            # 먼저 시작했던 요청의 늦은 성공으로 새 대기를 해제하지 않는다.
            self.failures = 0


@dataclass(eq=False)
class _Ticket:
    model: _Model
    retry: bool
    retry_at: float
    deadline: float
    jitter: float
    work: Work = Work()
    passed: int = 0

    @property
    def retry_ready_at(self) -> float:
        # 공용 대기가 연장되어도 재시도마다 한 번 뽑은 분산 시간을 유지한다.
        return max(self.retry_at, self.model.cooldown_until) + self.jitter

    @property
    def ready_at(self) -> float:
        return max(self.retry_ready_at, self.model.next_start)


class BedrockLimiter:
    def __init__(
        self,
        *,
        interval=BEDROCK_MIN_INTERVAL,
        timeout=BEDROCK_QUEUE_TIMEOUT,
        policy: Policy = Policy(),
        capacity: int | None = None,
    ):
        self.queue = FairQueue(policy)
        self.capacity = capacity
        self._models: dict[str, _Model] = defaultdict(_Model)
        self._pending: list[_Ticket] = []
        self._active = 0
        self._changed = asyncio.Event()
        self.interval = interval
        self.timeout = timeout

    def _choice(self, now: float) -> Choice | None:
        capacity = BEDROCK_CONCURRENCY if self.capacity is None else self.capacity
        return self.queue.choose(self._pending, now, self._active, capacity, self.interval)

    def _next(self, now: float) -> _Ticket | None:
        choice = self._choice(now)
        return choice.ticket if choice else None

    async def _acquire(
        self,
        model: _Model,
        timing: RequestTiming | None,
        work: Work,
        identify: Callable[[], Awaitable[QuotaSubject]] | None,
    ) -> tuple[float, Work, bool]:
        loop = asyncio.get_running_loop()
        budget = _current.get() or WaitBudget(limit=self.timeout)
        entered = loop.time()
        budget.limit = min(self.timeout, budget.limit)
        deadline = entered + budget.remaining
        if timing is not None:
            timing.observed = True
        if work.lane is Lane.SHORT and (budget.sent or work.owner is None):
            work = Work(Lane.DIRECT, work.owner)
        if deadline <= entered or not self.queue.admit(work.lane):
            raise BedrockQueueTimeout
        ticket = None
        acquired = False
        try:
            # Limit outstanding lookups by class. DB resolution must not take a
            # model slot or extend the caller's original queue deadline.
            if identify is not None:
                cooldown = model.cooldown_until
                retry = max(budget.retry_at, cooldown) + budget.retry_jitter
                try:
                    async with asyncio.timeout_at(deadline):
                        work = Work(work.lane, await identify())
                except TimeoutError:
                    raise BedrockQueueTimeout from None
                finally:
                    if timing is not None:
                        timing.record_wait(entered, loop.time(), cooldown, retry)
            if not self.queue.enqueue(work):
                raise BedrockQueueTimeout
            ticket = _Ticket(
                model, budget.sent > 0, budget.retry_at, deadline, budget.retry_jitter, work
            )
            self._pending.append(ticket)
            while True:
                now = loop.time()
                ready_at = ticket.ready_at
                if now >= deadline or ready_at >= deadline:
                    # 이미 마감 안에 전송할 수 없으면 남은 시간 동안 줄을 막지 않는다.
                    raise BedrockQueueTimeout
                # 단일 이벤트 루프. 순서 확인과 자리 확보 사이에는 양보하지 않는다.
                choice = self._choice(now) if ready_at <= now else None
                if choice is not None and choice.ticket is ticket:
                    check_before_send()
                    self.queue.start(choice, now, self._pending)
                    acquired = True
                    self._active += 1
                    model.start(now, self.interval)
                    budget.sent += 1
                    budget.retry_at = budget.retry_jitter = 0
                    return now, work, choice.turn is Lane.SHORT
                # 다른 요청의 종료·취소 또는 내 전송 가능 시각 중 먼저 온 쪽에서 다시 판단한다.
                self._changed.clear()
                wake = ready_at if ready_at > now else deadline
                if now < self.queue.warm_until:
                    wake = min(wake, self.queue.warm_until)
                # 깨어났을 때는 다른 요청의 429로 대기 종료 시각이 바뀌었을 수 있다.
                cooldown, retry = model.cooldown_until, ticket.retry_ready_at
                try:
                    async with asyncio.timeout_at(wake):
                        await self._changed.wait()
                except TimeoutError:
                    pass
                finally:
                    if timing is not None:
                        timing.record_wait(now, loop.time(), cooldown, retry)
        finally:
            budget.waited += loop.time() - entered
            if ticket is None:
                self.queue.outstanding[work.lane] -= 1
            else:
                self._pending.remove(ticket)
                self.queue.dequeue(work)
                if not acquired:
                    self.queue.finish(work)
            self._changed.set()

    @asynccontextmanager
    async def request(
        self,
        model_id: str,
        *,
        timing: RequestTiming | None = None,
        cancellable: bool = False,
        work: Work = Work(),
        identify: Callable[[], Awaitable[QuotaSubject]] | None = None,
    ):
        """비동기 전송만 취소할 수 있다. 전송이 실제로 끝나야 자리를 돌려준다."""
        model = self._models[model_id]
        started, work, protected = await self._acquire(model, timing, work, identify)
        loop = asyncio.get_running_loop()
        pending: asyncio.Future | None = None
        interrupted: asyncio.Future | None = None
        http_response = None

        def received(response):
            nonlocal http_response
            http_response = response

        async def close_after_read(read: asyncio.Future, stream) -> None:
            if not read.done():
                await asyncio.wait((read,))
            await stream.aclose()

        async def wait[T](call: Awaitable[T], *, stream=None, closing: bool = False) -> T:
            nonlocal pending, interrupted
            if closing:
                interrupted = pending
            before = loop.time()
            if cancellable and http_response is None:
                # 응답을 여는 태스크에만 연결한다. 조각 사이의 소비자에게 문맥을 남기지 않는다.
                token = _receiving.set(received)
                try:
                    pending = asyncio.ensure_future(call)
                finally:
                    _receiving.reset(token)
            else:
                pending = asyncio.ensure_future(call)
            try:
                return await asyncio.shield(pending)
            except asyncio.CancelledError:
                # 스레드에서 동작하는 SDK는 감싼 태스크만 취소하면 자리를 너무 일찍 내준다.
                # EOF도 anext 안에서 aclose를 기다린다. 닫기가 시작된 전송은 끝까지 기다린다.
                if cancellable and not closing:
                    if http_response is None or not http_response.is_closed:
                        pending.cancel()
                    elif stream is None and not pending.done():
                        # 단건 응답은 닫기를 마친 뒤 SDK가 사용량을 해석한다. 답은 버리되
                        # 정산은 완료된 본문을 읽은 뒤에 한다. 새 데이터를 기다리지는 않는다.
                        await asyncio.wait((pending,))
                if stream is not None:
                    # 읽기가 이미 끝났어도 소비자가 조각을 받기 직전에 취소될 수 있다.
                    interrupted = pending
                    pending = loop.create_task(close_after_read(pending, stream))
                raise
            finally:
                # 스트림 조각 사이에 소비자가 처리한 시간은 응답 대기에 넣지 않는다.
                if timing is not None:
                    timing.sdk_response += loop.time() - before

        def release(task: asyncio.Future | None) -> None:
            self._active -= 1
            self.queue.finish(work, running=True, protected=protected)
            completed = task is not None and not task.cancelled()
            error = task.exception() if completed else None
            if interrupted is not None:
                # 정리의 성공으로 중단된 읽기의 429 대기를 지우지 않는다.
                error = None if interrupted.cancelled() else interrupted.exception()
                completed = False
            model.finish(started, error, completed=completed)
            self._changed.set()

        try:
            yield wait
        finally:
            # LangChain이 스레드에서 실행 중인 SDK 호출은 코루틴 취소만으로 멈추지 않는다.
            if pending is not None and not pending.done():
                pending.add_done_callback(release)
            else:
                release(pending)


def shared_limiter() -> BedrockLimiter:
    # 루프가 직접 보관해야 다른 루프가 호출해도 진행 중인 자리와 429 대기가 유지된다.
    loop = asyncio.get_running_loop()
    limiter = getattr(loop, "_hearts_bedrock_limiter", None)
    if limiter is None:
        try:
            mode = Allocation(os.getenv("HEARTS_LLM_ALLOCATION", "shared"))
        except ValueError:
            # 잘못된 배정 설정은 모델 요청을 만들기 전의 정책 보류다.
            raise BudgetExceeded("policy_unavailable") from None
        limiter = BedrockLimiter(policy=Policy(mode))
        setattr(loop, "_hearts_bedrock_limiter", limiter)
    return limiter
