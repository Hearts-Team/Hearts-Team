"""같은 판단의 재시도 시각을 공용 모델 대기열에 전달한다."""

import logging
import random
from asyncio import sleep
from collections.abc import Awaitable, Callable, Sequence

from botocore.exceptions import ClientError
from openai import APIStatusError

from .bedrock_limiter import (
    BedrockQueueTimeout,
    WaitBudget,
    check_before_send,
    defer_retry,
    wait_scope,
)
from .bedrock_limiter import is_throttled as throttled
from .budget import BudgetExceeded
from .llm_recovery import Failure, classify, retry_after

logger = logging.getLogger(__name__)


class BedrockRetryExhausted(ClientError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


class OpenAIRetryExhausted(RuntimeError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


def _exhausted(exc: ClientError | APIStatusError) -> Exception:
    if isinstance(exc, APIStatusError):
        return OpenAIRetryExhausted("OpenAI 요청 제한")
    return BedrockRetryExhausted(exc.response, exc.operation_name)


def failure_code(exc: Exception) -> str | None:
    if isinstance(exc, BudgetExceeded):
        return "BUDGET_EXCEEDED"
    if isinstance(exc, BedrockQueueTimeout):
        return "QUEUE_TIMEOUT"
    if isinstance(exc, (BedrockRetryExhausted, OpenAIRetryExhausted)):
        return "RETRY_EXHAUSTED"
    failure = classify(exc)
    if failure is Failure.QUOTA:
        return "OPENAI_QUOTA"
    if failure is Failure.ACCESS and isinstance(exc, APIStatusError):
        return "OPENAI_ACCESS"
    if failure is Failure.THROTTLED:
        return "OPENAI_THROTTLED" if isinstance(exc, APIStatusError) else "BEDROCK_THROTTLED"
    if failure.retryable:
        return "MODEL_UNAVAILABLE"
    return None


async def retry_model[T](
    call: Callable[[], Awaitable[T]],
    delays: Sequence[float] = (),
    *,
    budget: WaitBudget | None = None,
    can_retry: Callable[[], bool] | None = None,
) -> T:
    """부분 출력이 없을 때 같은 모델 단계만 반복한다. 대기 만료는 재시도하지 않는다."""
    last_error = None
    with wait_scope(budget) as budget:
        for attempt in range(len(delays) + 1):
            check_before_send()
            try:
                return await call()
            except BedrockQueueTimeout as exc:
                # 첫 전송 전 만료와 이미 전송한 호출의 재시도 만료를 구분한다.
                if last_error is None:
                    raise
                if throttled(last_error):
                    raise _exhausted(last_error) from exc
                raise last_error from exc
            except Exception as exc:
                failure = classify(exc)
                if not delays or not failure.can_retry_interactive(attempt):
                    raise
                if can_retry and not can_retry():
                    raise
                if attempt < len(delays):
                    delay = max(delays[attempt], retry_after(exc))
                    jitter = random.random()
                    if delay + jitter < budget.remaining:
                        last_error = exc
                        logger.info("모델 호출 실패 (%s), 재시도 %d", failure.name, attempt + 1)
                        await defer_retry(delay, jitter=jitter, fallback=sleep)
                        continue
                if throttled(exc):
                    raise _exhausted(exc) from exc
                raise


# 기존 호출부와의 호환성을 유지한다.
retry_throttled = retry_model
