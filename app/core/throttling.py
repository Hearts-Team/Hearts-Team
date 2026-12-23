"""Bedrock 요청 제한 판별과 재시도."""

import logging
import random
from asyncio import sleep
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeVar

from botocore.exceptions import ClientError

from .config import MAX_THROTTLE_WAIT

logger = logging.getLogger(__name__)
Result = TypeVar("Result")


def throttled(exc: BaseException) -> bool:
    return (
        isinstance(exc, ClientError)
        and exc.operation_name in {"Converse", "ConverseStream"}
        and exc.response.get("Error", {}).get("Code") == "ThrottlingException"
    )


async def retry_throttled(
    call: Callable[[], Awaitable[Result]], delays: Sequence[float] = ()
) -> Result:
    """요청 제한일 때만 delays의 간격으로 다시 부른다. 다른 오류는 바로 전달한다."""
    waited = 0.0
    for delay in delays:
        try:
            return await call()
        except ClientError as exc:
            if not throttled(exc) or waited >= MAX_THROTTLE_WAIT:
                raise
            delay = min(MAX_THROTTLE_WAIT - waited, delay + random.random())
            waited += delay
            logger.info("Bedrock 요청 제한, %.1f초 뒤 재시도", delay)
            await sleep(delay)
    return await call()
