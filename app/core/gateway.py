"""모듈은 판단의 역할을 고른다. 모델 전송은 llm, 도구 실행과 승인은 Runtime이 맡는다."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import contextmanager

from langchain_core.messages import BaseMessage, BaseMessageChunk
from pydantic import BaseModel

from .bedrock_limiter import WaitBudget
from .config import BEDROCK_THROTTLE_DELAYS, ModelRole, ModelRoutes
from .throttling import retry_throttled
from .usage import UsageTracker, active_usage, model_step, using


def build(role: ModelRole, routes: ModelRoutes | None = None):
    """SDK 초기화가 블로킹될 수 있으므로 비동기 경로에서는 to_thread로 호출한다."""
    from .llm import create_bedrock_model, create_openai_model

    tracker = active_usage.get()
    routes = routes or (tracker and tracker.routes) or ModelRoutes.load()
    model_id = routes.select(role)
    if model_id == "mock":
        raise ValueError("Mock 실행에는 모의 모델을 전달하세요.")
    if routes.uses_openai(role):
        return create_openai_model(model_id=model_id)
    return create_bedrock_model(browser=role == ModelRole.BROWSER_PLAN, model_id=model_id)


@contextmanager
def step(role: ModelRole, context: UsageTracker | None = None):
    """한 판단 안의 형식 재요청과 429 재시도는 같은 호출 ID를 쓴다."""
    tracker = context or active_usage.get() or UsageTracker()
    if tracker.routes is None:
        tracker.routes = ModelRoutes.load()
    with using(tracker), model_step(role=role):
        yield tracker


async def resolve(role: ModelRole, model=None):
    """기존 모듈이 주입한 모델을 기본으로 유지한다. 별도 설정이 있을 때만 교체한다."""
    tracker = active_usage.get()
    routes = tracker.routes if tracker else None
    if model is not None and (not routes or role not in routes.overrides):
        return model
    if tracker is None:
        return await asyncio.to_thread(build, role, routes)
    if role not in tracker.clients:
        tracker.clients[role] = await asyncio.to_thread(build, role, routes)
    return tracker.clients[role]


async def invoke(
    *,
    role: ModelRole,
    messages,
    tools=(),
    context: UsageTracker | None = None,
    model=None,
    delays: Sequence[float] = BEDROCK_THROTTLE_DELAYS,
    budget: WaitBudget | None = None,
    **options,
) -> BaseMessage:
    with step(role, context):
        chat = await resolve(role, model)
        chain = chat.bind_tools(tools) if tools else chat
        return await retry_throttled(
            lambda: chain.ainvoke(messages, **options), delays, budget=budget
        )


async def structured[T: BaseModel](
    *,
    role: ModelRole,
    messages,
    schema: type[T],
    context: UsageTracker | None = None,
    model=None,
    delays: Sequence[float] = BEDROCK_THROTTLE_DELAYS,
    **options,
) -> T:
    with step(role, context):
        chat = await resolve(role, model)
        chain = chat.with_structured_output(schema)
        result = await retry_throttled(lambda: chain.ainvoke(messages, **options), delays)
        if not isinstance(result, schema):
            raise RuntimeError("구조화된 모델 응답이 없습니다.")
        return result


async def stream(
    *,
    role: ModelRole,
    messages,
    on_chunk: Callable[[BaseMessageChunk], None],
    context: UsageTracker | None = None,
    model=None,
    delays: Sequence[float] = BEDROCK_THROTTLE_DELAYS,
    budget: WaitBudget | None = None,
    **options,
) -> None:
    """첫 조각을 받기 전까지만 재시도한다. 소비자 오류로 발화가 반복되지 않는다."""
    received = False
    with step(role, context):
        chat = await resolve(role, model)

        async def read():
            nonlocal received
            async for chunk in chat.astream(messages, **options):
                received = True
                on_chunk(chunk)

        await retry_throttled(read, delays, budget=budget, can_retry=lambda: not received)
