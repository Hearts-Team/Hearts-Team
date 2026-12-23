"""공용 API의 Bedrock 호출 수, 모델별 시작 간격과 429 대기를 관리한다."""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import TypeGuard

from botocore.exceptions import ClientError

from .config import (
    BEDROCK_CONCURRENCY,
    BEDROCK_MIN_INTERVAL,
    BEDROCK_QUEUE_TIMEOUT,
    BEDROCK_THROTTLE_DELAYS,
)


class BedrockQueueTimeout(TimeoutError):
    """호출을 시작하기 전에 대기 한도를 초과했다."""


def is_throttled(exc: BaseException | None) -> TypeGuard[ClientError]:
    return (
        isinstance(exc, ClientError)
        and exc.operation_name in {"Converse", "ConverseStream"}
        and (
            exc.response.get("Error", {}).get("Code") == "ThrottlingException"
            or exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 429
        )
    )


def _retry_after(exc: ClientError) -> float:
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
class _Model:
    queue: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_start: float = 0
    cooldown_until: float = 0
    failures: int = 0

    def finish(self, started: float, error: BaseException | None) -> None:
        if is_throttled(error):
            step = min(self.failures, len(BEDROCK_THROTTLE_DELAYS) - 1)
            delay = max(BEDROCK_THROTTLE_DELAYS[step], _retry_after(error))
            until = asyncio.get_running_loop().time() + delay
            self.cooldown_until = max(self.cooldown_until, until)
            self.failures += 1
        elif error is None and started >= self.cooldown_until:
            # 먼저 시작했던 요청의 늦은 성공으로 새 대기를 해제하지 않는다.
            self.failures = 0


class BedrockLimiter:
    def __init__(self, *, interval=BEDROCK_MIN_INTERVAL, timeout=BEDROCK_QUEUE_TIMEOUT):
        self._slots = asyncio.BoundedSemaphore(BEDROCK_CONCURRENCY)
        self._models: dict[str, _Model] = defaultdict(_Model)
        self.interval = interval
        self.timeout = timeout

    async def _acquire(self, model: _Model) -> float:
        now = asyncio.get_running_loop().time
        try:
            async with asyncio.timeout(self.timeout), model.queue:
                while True:
                    # 같은 모델의 선두만 기다린다. 이때 다른 모델은 두 자리를 모두 쓸 수 있다.
                    delay = max(model.next_start, model.cooldown_until) - now()
                    if delay > 0:
                        await asyncio.sleep(delay)
                        continue
                    await self._slots.acquire()
                    started = now()
                    # 자리를 기다리는 동안 앞선 요청이 429를 받았을 수 있다.
                    if started < model.cooldown_until:
                        self._slots.release()
                        continue
                    model.next_start = started + self.interval
                    return started
        except TimeoutError as exc:
            raise BedrockQueueTimeout from exc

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
            self._slots.release()
            if task is not None and not task.cancelled():
                model.finish(started, task.exception())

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
