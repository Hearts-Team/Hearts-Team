"""OpenAI Responses와 Bedrock Converse에 공통 요청 제한과 사용량 집계를 적용한다."""

from collections.abc import AsyncGenerator

from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import ToolMessage
from langchain_openai import ChatOpenAI
from openai import DefaultAsyncHttpxClient

from .bedrock_limiter import track_http_response
from .config import (
    SEARCH_ANSWER_MAX_TOKENS,
    BedrockConfig,
    BedrockPreset,
    openai_api_key,
    openai_model_id,
)
from .send_guard import check_bedrock_send, check_openai_send
from .usage import register_stream, transmission


class _LimitedModel:
    """도구 바인딩 후에도 채팅, 음성, 브라우저의 각 추론 시도에 같은 제한을 적용한다."""

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        # 웹 검색과 공공 API 결과를 종합할 때만 답변과 출처를 담을 여유를 둔다.
        for message in reversed(messages):
            if not isinstance(message, ToolMessage):
                break
            if (message.name or "").startswith("kr_"):
                if (self.max_tokens or 0) < SEARCH_ANSWER_MAX_TOKENS:
                    kwargs.setdefault("max_tokens", SEARCH_ANSWER_MAX_TOKENS)
                break
            if message.name in ("web_search", "find_nearby_places", "show_on_map"):
                kwargs.setdefault("max_tokens", SEARCH_ANSWER_MAX_TOKENS)
                break
        async with transmission(self, messages, kwargs, guarded_sdk=True) as (wait, usage):
            generate = super()._agenerate

            async def receive():
                result = await generate(messages, stop=stop, run_manager=run_manager, **kwargs)
                if result.generations:
                    usage.observe(result.generations[0].message)
                return result

            return await wait(receive())

    def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        return register_stream(self._read_stream(messages, stop, run_manager, kwargs))

    async def _read_stream(self, messages, stop, run_manager, kwargs):
        async with transmission(self, messages, kwargs, guarded_sdk=True) as (wait, usage):
            # OpenAI는 Responses만 사용한다. 중간 반복기 대신 HTTP 응답을 소유한 반복기를 닫는다.
            stream = self._astream_responses if isinstance(self, ChatOpenAI) else super()._astream
            chunks = stream(messages, stop=stop, run_manager=run_manager, **kwargs)

            async def read():
                # 소비자가 조각을 받기 직전에 취소돼도 이미 도착한 사용량은 정산한다.
                chunk = await anext(chunks, None)
                if chunk is not None:
                    usage.observe(chunk.message)
                return chunk

            while (chunk := await wait(read(), stream=chunks)) is not None:
                try:
                    yield chunk
                except GeneratorExit:
                    # SDK가 반환한 비동기 생성기는 조각 사이에 직접 닫는다.
                    if isinstance(chunks, AsyncGenerator):
                        await wait(chunks.aclose(), closing=True)
                    raise


class _LimitedBedrock(_LimitedModel, ChatBedrockConverse):
    pass


class _LimitedOpenAI(_LimitedModel, ChatOpenAI):
    @property
    def model_id(self) -> str:
        return self.model_name

    @property
    def region_name(self) -> str:
        # 기존 모델별 사용량 형식에서 AWS 리전과 구별한다.
        return "openai"

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        # Responses 변환 시 생성자의 max_completion_tokens가 호출별 max_tokens를 덮어쓰지 않게 한다.
        if "max_tokens" in kwargs:
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
        return super()._get_request_payload(input_, stop=stop, **kwargs)

    def with_structured_output(self, schema, **kwargs):
        # Memory의 선택·추출 스키마를 기존 Pydantic 검증과 함께 사용한다.
        kwargs.setdefault("method", "function_calling")
        return super().with_structured_output(schema, **kwargs)


def create_openai_model(*, model_id: str | None = None, api_key: str | None = None) -> ChatOpenAI:
    """Gateway의 한 시도가 환경 프록시나 리다이렉트로 다시 전송되지 않게 한다."""
    model = _LimitedOpenAI(
        model=model_id or openai_model_id(),
        api_key=openai_api_key() if api_key is None else api_key,
        openai_proxy=None,
        http_async_client=DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False),
        base_url="https://api.openai.com/v1",
        use_responses_api=True,
        output_version="responses/v1",
        store=False,
        include=["reasoning.encrypted_content"],
        reasoning={"effort": "low"},
        max_tokens=1024,
        max_retries=0,
        timeout=60,
    )
    before = model.root_async_client._client.event_hooks["request"]
    if check_openai_send not in before:
        before.append(check_openai_send)
    # 응답을 받은 뒤 취소되더라도 해당 응답의 사용량만 대조한다.
    hooks = model.root_async_client._client.event_hooks["response"]
    if track_http_response not in hooks:
        hooks.append(track_http_response)
    return model


def create_bedrock_model(
    *, browser: bool = False, preset: BedrockPreset | None = None, model_id: str | None = None
) -> ChatBedrockConverse:
    """로컬에서는 AWS_PROFILE을, 배포 환경에서는 실행 역할을 사용할 수 있다."""
    settings = BedrockConfig.from_env(browser=browser, preset=preset, model_id=model_id)
    model = _LimitedBedrock(
        model_id=settings.model_id,
        region_name=settings.region,
        max_tokens=settings.max_tokens,
        **({"temperature": 0, "disable_streaming": True} if browser else {}),
        config=Config(
            connect_timeout=settings.connect_timeout,
            read_timeout=settings.read_timeout,
            retries={"total_max_attempts": settings.total_max_attempts},
            proxies={},
        ),
    )

    # langchain-aws 1.10.4는 Converse 본문의 projectIdentifier를 직접 지원하지 않는다.
    # 이 클라이언트에서만 SDK가 요청을 검증하기 전에 프로젝트를 지정한다.
    def set_project(params, **kwargs):
        params["projectIdentifier"] = settings.project_id

    for operation in ("Converse", "ConverseStream"):
        model.client.meta.events.register(
            f"provide-client-params.bedrock-runtime.{operation}", set_project
        )
    model.client.meta.events.register_last(
        "before-send", check_bedrock_send, unique_id="hearts-model-send"
    )
    return model
