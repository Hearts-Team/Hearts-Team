"""모듈은 판단의 역할을 고른다. 모델 전송은 llm, 도구 실행과 승인은 Runtime이 맡는다."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from datetime import datetime

from langchain_core.messages import BaseMessage, BaseMessageChunk
from pydantic import BaseModel, ValidationError

from . import plan_routing
from .bedrock_limiter import EvidenceChanged, WaitBudget, verify_evidence
from .config import BEDROCK_THROTTLE_DELAYS, ModelRole, ModelRoutes
from .throttling import retry_model
from .usage import UsageTracker, active_usage, model_step, stream_attempt, using


def select_plan(
    request: dict[str, object], *, evidence: plan_routing.Evidence, now: datetime
) -> plan_routing.Decision:
    """혼합 정책의 배정 전 판정만 반환한다. evidence는 인증한 서버 기록에서 구성한다."""
    if not isinstance(evidence, plan_routing.Evidence):
        return plan_routing.Decision("deny", "invalid_evidence")
    try:
        # 검증을 건너뛰는 model_copy(update=...)로 만든 내부 자료도 그대로 신뢰하지 않는다.
        evidence = plan_routing.Evidence.model_validate(evidence)
    except ValidationError:
        return plan_routing.Decision("deny", "invalid_evidence")
    call = evidence.call
    role = ModelRole.AGENT if evidence.purpose == "initial_read" else ModelRole.REASON
    expected = {
        "schema": "feature.v1",
        "model_call_id": call.model_call_id,
        "role": role.value,
        "input_ref": call.input_ref,
        "input_version": call.input_version,
        "output": "plan_candidate",
    }
    # Python에서 True와 1, 1.0은 같지만 선별본 버전에서는 구분한다.
    if (
        type(request) is not dict
        or request.keys() != expected.keys()
        or any(
            type(request[key]) is not type(value) or request[key] != value
            for key, value in expected.items()
        )
    ):
        return plan_routing.Decision("deny", "request_mismatch")
    return plan_routing.evaluate(evidence, now=now)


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
def step(role: ModelRole, context: UsageTracker | None = None, *, answer: type | None = None):
    """한 판단 안의 형식 재요청은 같은 호출 ID를 쓴다. answer는 요청할 응답 형식이다."""
    tracker = context or active_usage.get() or UsageTracker()
    if tracker.routes is None:
        tracker.routes = ModelRoutes.load()
    with using(tracker), model_step(role=role, answer=answer and answer.__name__):
        yield tracker


async def resolve(role: ModelRole, model=None):
    """일반 모델은 역할 설정으로 교체한다. 브라우저 전용으로 이미 선택한 모델은 유지한다."""
    # BrowserGateway requests automatic routing with model=None. An explicit
    # browser client is dedicated to this role, never a fallback conversation model.
    if role == ModelRole.BROWSER_PLAN and model is not None:
        return model
    tracker = active_usage.get()
    routes = tracker.routes if tracker else None
    if model is not None and (not routes or role not in routes.overrides):
        return model
    if tracker is None or routes is None:
        return await asyncio.to_thread(build, role, routes)
    # 자동 선택에서 여러 역할이 같은 OpenAI 클라이언트를 사용한다. 집계는 역할별로 유지한다.
    key = role
    if routes.automatic and routes.uses_openai(role):
        key = routes.select(role)
        if getattr(model, "model_id", None) == key:
            return model
    loop = asyncio.get_running_loop()
    client_key = (loop, key)
    if client_key in tracker.clients:
        return tracker.clients[client_key]

    pending = tracker.client_builds.get(client_key)
    if pending is None:
        pending = loop.create_task(asyncio.to_thread(build, role, routes))
        tracker.client_builds[client_key] = pending

        def finish(task: asyncio.Task) -> None:
            # 대기자가 모두 취소되어도 예외를 회수하고, 실패한 초기화는 다음에 다시 시도한다.
            del tracker.client_builds[client_key]
            if not task.cancelled() and task.exception() is None:
                tracker.clients[client_key] = task.result()

        pending.add_done_callback(finish)
    # 한 역할의 취소로 다른 역할이 기다리는 SDK 초기화를 중단하지 않는다.
    return await asyncio.shield(pending)


class ToolBindings:
    """같은 Runtime의 도구 목록을 모델이 바뀔 때만 다시 연결한다."""

    def __init__(self, tools):
        self.tools = tuple(tools)
        self._model = None
        self._chain = None

    def bind(self, model):
        if self._model is not model:
            self._chain = model.bind_tools(self.tools) if self.tools else model
            self._model = model
        return self._chain


async def _attempt(chain, messages, options):
    # 서버의 검증 함수는 LangChain 옵션에 섞지 않는다.
    while True:
        request = await messages() if callable(messages) else messages
        try:
            result = await chain.ainvoke(request, **options)
        except EvidenceChanged:
            # 전송 순서나 예산을 기다리는 동안 바뀌었다. 보내지 않았으므로 남은 근거로 다시 만든다.
            if not callable(messages):
                raise
            continue
        # 이미 보낸 요청의 답은 근거가 바뀌었으면 쓰지 않는다.
        await verify_evidence()
        return result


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
    from .plan_transport import PlanBinding, invoke_plan

    if isinstance(tools, PlanBinding):
        # 최초 계획과 심층 계획만 서버가 명시적으로 등록한다. 교정·대안 요청은 기존 경로다.
        if options:
            raise ValueError("등록된 계획의 전송 옵션은 Gateway가 정합니다.")
        return await invoke_plan(tools, role, messages, context or active_usage.get(), budget)
    with step(role, context):
        chat = await resolve(role, model)
        # 기억이 있는 실행에서 확장한 한도만 전달한다. 평상시에는 검색 전용 한도를 덮지 않는다.
        if (
            tools
            and chat is not model
            and (getattr(model, "max_tokens", None) or 0) > (getattr(chat, "max_tokens", None) or 0)
        ):
            options.setdefault("max_tokens", model.max_tokens)
        bindings = tools if isinstance(tools, ToolBindings) else ToolBindings(tools)
        chain = bindings.bind(chat)
        return await retry_model(lambda: _attempt(chain, messages, options), delays, budget=budget)


async def structured[T: BaseModel](
    *,
    role: ModelRole,
    messages,
    schema: type[T],
    context: UsageTracker | None = None,
    model=None,
    delays: Sequence[float] = BEDROCK_THROTTLE_DELAYS,
    budget: WaitBudget | None = None,
    **options,
) -> T:
    with step(role, context, answer=schema):
        chat = await resolve(role, model)
        chain = chat.with_structured_output(schema)
        result = await retry_model(
            lambda: _attempt(chain, messages, options), delays, budget=budget
        )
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
    """미전송 상태에서 근거가 바뀐 경우만 입력을 다시 만든다. 빈 조각도 수신으로 본다."""
    received = False
    with step(role, context):
        chat = await resolve(role, model)

        async def read():
            nonlocal received
            while True:
                request = await messages() if callable(messages) else messages
                try:
                    async with stream_attempt(chat.astream(request, **options)) as chunks:
                        async for chunk in chunks:
                            received = True
                            await verify_evidence()
                            on_chunk(chunk)
                except EvidenceChanged:
                    # 첫 조각을 받았으면 이미 보낸 요청이다.
                    if received or not callable(messages):
                        raise
                    continue
                # 마지막 조각 뒤 종료와 정산을 기다리는 동안에도 바뀔 수 있다.
                await verify_evidence()
                return

        await retry_model(read, delays, budget=budget)
