"""AWS SDK의 기본 인증 경로로 Bedrock Converse 모델을 생성한다."""

from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import ToolMessage

from .bedrock_limiter import shared_limiter
from .config import SEARCH_ANSWER_MAX_TOKENS, BedrockConfig
from .usage import current_timing, track_request


class _LimitedBedrock(ChatBedrockConverse):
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
            if message.name == "web_search":
                kwargs.setdefault("max_tokens", SEARCH_ANSWER_MAX_TOKENS)
                break
        async with shared_limiter().request(self.model_id, timing=current_timing()) as wait:
            with track_request(self.region_name, self.model_id) as usage:
                result = await wait(super()._agenerate(messages, stop, run_manager, **kwargs))
                if result.generations:
                    usage.observe(result.generations[0].message)
                return result

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        async with shared_limiter().request(self.model_id, timing=current_timing()) as wait:
            with track_request(self.region_name, self.model_id) as usage:
                chunks = super()._astream(messages, stop, run_manager, **kwargs)
                while (chunk := await wait(anext(chunks, None))) is not None:
                    usage.observe(chunk.message)
                    yield chunk


def create_bedrock_model(*, browser: bool = False) -> ChatBedrockConverse:
    """로컬에서는 AWS_PROFILE을, 배포 환경에서는 실행 역할을 사용할 수 있다."""
    settings = BedrockConfig.from_env(browser=browser)
    model = _LimitedBedrock(
        model_id=settings.model_id,
        region_name=settings.region,
        max_tokens=settings.max_tokens,
        **({"temperature": 0, "disable_streaming": True} if browser else {}),
        config=Config(
            connect_timeout=settings.connect_timeout,
            read_timeout=settings.read_timeout,
            retries={"total_max_attempts": settings.total_max_attempts},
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
    return model
