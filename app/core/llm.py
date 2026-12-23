"""AWS SDK의 기본 인증 경로로 Bedrock Converse 모델을 생성한다."""

from botocore.config import Config
from langchain_aws import ChatBedrockConverse

from .config import BedrockConfig


def create_bedrock_model(*, browser: bool = False) -> ChatBedrockConverse:
    """로컬에서는 AWS_PROFILE을, 배포 환경에서는 실행 역할을 사용할 수 있다."""
    settings = BedrockConfig.from_env(browser=browser)
    model = ChatBedrockConverse(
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
