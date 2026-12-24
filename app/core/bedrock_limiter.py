"""공용 API의 Bedrock 호출 수, 모델별 시작 간격과 429 대기를 관리한다."""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import TypeGuard

from botocore.exceptions import ClientError

from .config import (
    BEDROCK_CONCURRENCY,
    BEDROCK_FIRST_BURST,
    BEDROCK_IDLE_RESET,
    BEDROCK_MIN_INTERVAL,
    BEDROCK_QUEUE_TIMEOUT,
    BEDROCK_THROTTLE_DELAYS,
)


class BedrockQueueTimeout(TimeoutError):
    """호출을 시작하기 전에 대기 한도를 초과했다."""


def is_throttled(exc: BaseException | None) -> TypeGuard[ClientError]:
    return (
        isinstance(exc, ClientError)
        and exc.operation_name
        in {"Converse", "ConverseStream", "InvokeModel", "InvokeModelWithResponseStream"}
        and (
            exc.response.get("Error", {}).get("Code") == "ThrottlingException"
            or exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 429
        )
    )


def retry_after(exc: ClientError) -> float:
    headers = exc.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    value = str(headers.get("retry-after", headers.get("Retry-After", ""))).strip()
    if not value:
        return 0
    try:
        if value.isdecimal():
            return float(value)
        return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


@dataclass
class WaitBudget:
    """한 모델 판단의 전송 전 대기만 누적한다. SDK 응답과 도구 실행 시간은 제외한다."""

    limit: float = BEDROCK_QUEUE_TIMEOUT
    waited: float = 0
    sent: int = 0
    retry_at: float = 0

    @property
    def remaining(self) -> float:
        return max(0, self.limit - self.waited)


_current: ContextVar[WaitBudget | None] = ContextVar("bedrock_wait", default=None)


@contextmanager
def wait_scope(budget: WaitBudget | None = None):
    """LangChain이 만든 하위 태스크까지 같은 판단의 전송 순서와 대기 한도를 전달한다."""
    budget = budget or WaitBudget()
    token = _current.set(budget)
    try:
        yield budget
    finally:
        _current.reset(token)


async def defer_retry(delay: float, *, fallback: Callable[[float], Awaitable[None]]) -> None:
    """전송 시각만 예약한다. 공용 제한기를 거치지 않는 모델만 직접 기다린다."""
    budget = _current.get()
    if budget is not None:
        if delay >= budget.remaining:
            raise BedrockQueueTimeout
        if budget.sent:
            budget.retry_at = asyncio.get_running_loop().time() + delay
            return
    await fallback(delay)
    if budget is not None:
        budget.waited += delay


@dataclass
class _Model:
    next_start: float = 0
    cooldown_until: float = 0
    failures: int = 0
    last_finish: float | None = None
    active: int = 0
    first_streak: int = 0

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
            step = min(self.failures, len(BEDROCK_THROTTLE_DELAYS) - 1)
            delay = max(BEDROCK_THROTTLE_DELAYS[step], retry_after(error))
            self.cooldown_until = max(self.cooldown_until, self.last_finish + delay)
            self.failures += 1
        elif completed and error is None and started >= self.cooldown_until:
            # 먼저 시작했던 요청의 늦은 성공으로 새 대기를 해제하지 않는다.
            self.failures = 0


@dataclass(eq=False)
class _Ticket:
    model: _Model
    retry: bool
    retry_at: float
    deadline: float

    @property
    def ready_at(self) -> float:
        return max(self.retry_at, self.model.next_start, self.model.cooldown_until)


class BedrockLimiter:
    def __init__(self, *, interval=BEDROCK_MIN_INTERVAL, timeout=BEDROCK_QUEUE_TIMEOUT):
        self._models: dict[str, _Model] = defaultdict(_Model)
        self._pending: list[_Ticket] = []
        self._active = 0
        self._changed = asyncio.Event()
        self.interval = interval
        self.timeout = timeout

    def _next(self, now: float) -> _Ticket | None:
        # 준비된 가장 오래된 요청의 모델 안에서만 우선순위를 바꾼다.
        ready = [t for t in self._pending if t.ready_at <= now < t.deadline]
        if not ready:
            return None
        model = ready[0].model
        prefer_retry = model.first_streak >= BEDROCK_FIRST_BURST
        return next((t for t in ready if t.model is model and t.retry == prefer_retry), ready[0])

    async def _acquire(self, model: _Model) -> float:
        loop = asyncio.get_running_loop()
        budget = _current.get() or WaitBudget(limit=self.timeout)
        entered = loop.time()
        budget.limit = min(self.timeout, budget.limit)
        deadline = entered + budget.remaining
        ticket = _Ticket(model, budget.sent > 0, budget.retry_at, deadline)
        self._pending.append(ticket)
        try:
            while True:
                now = loop.time()
                ready_at = ticket.ready_at
                if now >= deadline or ready_at >= deadline:
                    # 이미 마감 안에 전송할 수 없으면 남은 시간 동안 줄을 막지 않는다.
                    raise BedrockQueueTimeout
                # 단일 이벤트 루프. 순서 확인과 자리 확보 사이에는 양보하지 않는다.
                if self._active < BEDROCK_CONCURRENCY and self._next(now) is ticket:
                    self._active += 1
                    model.start(now, self.interval)
                    # 재시도가 실제로 전송 가능한 동안에만 연속 우선권을 센다.
                    if not ticket.retry and any(
                        t.model is model and t.retry and t.ready_at <= now < t.deadline
                        for t in self._pending
                    ):
                        model.first_streak += 1
                    else:
                        model.first_streak = 0
                    budget.sent += 1
                    return now
                # 다른 요청의 종료·취소 또는 내 전송 가능 시각 중 먼저 온 쪽에서 다시 판단한다.
                self._changed.clear()
                wake = ready_at if ready_at > now else deadline
                try:
                    async with asyncio.timeout_at(wake):
                        await self._changed.wait()
                except TimeoutError:
                    pass
        finally:
            budget.waited += loop.time() - entered
            self._pending.remove(ticket)
            self._changed.set()

    @asynccontextmanager
    async def request(self, model_id: str):
        """요청 하나의 응답 또는 스트림의 각 읽기를 반환된 wait로 기다린다."""
        model = self._models[model_id]
        started = await self._acquire(model)
        pending: asyncio.Future | None = None

        async def wait[T](call: Awaitable[T]) -> T:
            nonlocal pending
            pending = asyncio.ensure_future(call)
            return await asyncio.shield(pending)

        def release(task: asyncio.Future | None) -> None:
            self._active -= 1
            completed = task is not None and not task.cancelled()
            model.finish(started, task.exception() if completed else None, completed=completed)
            self._changed.set()

        try:
            yield wait
        finally:
            # LangChain이 스레드에서 실행 중인 SDK 호출은 코루틴 취소만으로 멈추지 않는다.
            if pending is not None and not pending.done():
                pending.add_done_callback(release)
            else:
                release(pending)


@lru_cache(maxsize=1)
def _limiter_for_loop(loop: asyncio.AbstractEventLoop) -> BedrockLimiter:
    # 공용 서버는 이벤트 루프 하나로 동작한다. 테스트나 재시작 시 이전 루프와 분리한다.
    return BedrockLimiter()


def shared_limiter() -> BedrockLimiter:
    return _limiter_for_loop(asyncio.get_running_loop())
