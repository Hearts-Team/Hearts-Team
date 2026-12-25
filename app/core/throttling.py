"""같은 판단의 재시도 시각을 공용 모델 대기열에 전달한다."""

import logging
import random
from asyncio import sleep
from collections.abc import Awaitable, Callable, Sequence

from botocore.exceptions import ClientError
from openai import AuthenticationError, NotFoundError, PermissionDeniedError, RateLimitError

from .bedrock_limiter import BedrockQueueTimeout, WaitBudget, defer_retry, retry_after, wait_scope
from .bedrock_limiter import is_throttled as throttled
from .budget import BudgetExceeded

logger = logging.getLogger(__name__)


class BedrockRetryExhausted(ClientError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


class OpenAIRetryExhausted(RuntimeError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


def _exhausted(exc: ClientError | RateLimitError) -> Exception:
    if isinstance(exc, RateLimitError):
        return OpenAIRetryExhausted("OpenAI 요청 제한")
    return BedrockRetryExhausted(exc.response, exc.operation_name)


def failure_code(exc: Exception) -> str | None:
    if isinstance(exc, BudgetExceeded):
        return "BUDGET_EXCEEDED"
    if isinstance(exc, BedrockQueueTimeout):
        return "QUEUE_TIMEOUT"
    if isinstance(exc, (BedrockRetryExhausted, OpenAIRetryExhausted)):
        return "RETRY_EXHAUSTED"
    if isinstance(exc, (AuthenticationError, NotFoundError, PermissionDeniedError)):
        return "OPENAI_ACCESS"
    if isinstance(exc, RateLimitError):
        return "OPENAI_THROTTLED" if throttled(exc) else "OPENAI_QUOTA"
    if throttled(exc):
        return "BEDROCK_THROTTLED"
    return None


async def retry_throttled[T](
    call: Callable[[], Awaitable[T]],
    delays: Sequence[float] = (),
    *,
    budget: WaitBudget | None = None,
    can_retry: Callable[[], bool] | None = None,
) -> T:
    """부분 출력이 없을 때 같은 모델 단계만 반복한다. 대기 만료는 재시도하지 않는다."""
    last_rejection = None
    with wait_scope(budget) as budget:
        for attempt in range(len(delays) + 1):
            try:
                return await call()
            except BedrockQueueTimeout as exc:
                # 첫 전송을 못 한 경우와 이미 429를 받은 뒤 재시도가 만료된 경우를 구분한다.
                if last_rejection is None:
                    raise
                raise _exhausted(last_rejection) from exc
            except (ClientError, RateLimitError) as exc:
                if not throttled(exc) or not delays or (can_retry and not can_retry()):
                    raise
                if attempt == len(delays):
                    raise _exhausted(exc) from exc
                delay = max(delays[attempt], retry_after(exc))
                jitter = random.random()
                if delay + jitter >= budget.remaining:
                    raise _exhausted(exc) from exc
                last_rejection = exc
                logger.info("모델 요청 제한 (%s), 재시도 %d", type(exc).__name__, attempt + 1)
                await defer_retry(delay, jitter=jitter, fallback=sleep)
