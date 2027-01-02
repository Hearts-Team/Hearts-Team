"""모델 실패를 분류하고 같은 판단의 자동 재전송을 차단한다."""

from collections.abc import Awaitable, Callable, Sequence

from botocore.exceptions import ClientError
from openai import APIStatusError

from .bedrock_limiter import (
    BedrockQueueTimeout,
    WaitBudget,
    check_before_send,
    wait_scope,
)
from .budget import BudgetExceeded
from .llm_recovery import Failure, classify


class BedrockRetryExhausted(ClientError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


class OpenAIRetryExhausted(RuntimeError):
    """마지막 429 이후 재시도 횟수나 남은 대기 시간이 부족하다."""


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
    if failure in (Failure.OUTAGE, Failure.UNCLEAR):
        return "MODEL_UNAVAILABLE"
    return None


async def retry_model[T](
    call: Callable[[], Awaitable[T]],
    delays: Sequence[float] = (),
    *,
    budget: WaitBudget | None = None,
) -> T:
    """delays는 호출부 호환용이다. 미접수와 지연 처리 불가를 증명하는 등록 경로는 아직 없다."""
    with wait_scope(budget):
        check_before_send()
        return await call()


# 기존 호출부와의 호환성을 유지한다.
retry_throttled = retry_model
