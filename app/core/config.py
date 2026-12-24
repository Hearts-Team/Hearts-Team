"""Agent Loop의 공통 한도와 Bedrock 실행 설정."""

import os
import re
from dataclasses import dataclass
from datetime import timedelta

# 도구를 한 번씩 20회 요청해도 음성 모드의 READY 판단과 최종 답변을 마칠 수 있다.
MAX_MODEL_CALLS = 22
MAX_TOOL_CALLS = 20
VOICE_ANSWER_MAX_TOKENS = 4096
SEARCH_ANSWER_MAX_TOKENS = 3072
# 기억을 함께 읽으면 추론이 길어져 기본값 1,024에서는 답을 쓰기 전에 끊길 수 있다.
MEMORY_ANSWER_MAX_TOKENS = 4096
MAX_BROWSER_STEPS = 30
MAX_BROWSER_MODEL_CALLS = 20
BROWSER_TIMEOUT = 120
# 단일 API 프로세스에서 모든 모델이 공유하는 동시 호출 수와 모델별 시작 간격(초).
BEDROCK_CONCURRENCY = 8
BEDROCK_MIN_INTERVAL = 0.0
BEDROCK_QUEUE_TIMEOUT = 30.0
BEDROCK_IDLE_RESET = 60.0
BEDROCK_FIRST_BURST = 4
# 같은 모델 단계의 첫 대기와 재시도 대기는 위 30초를 나눠 쓴다.
# MAX_THROTTLE_WAIT는 승인 후 재개를 포함한 상위 실행 전체의 누적 대기 상한이다.
BEDROCK_THROTTLE_DELAYS = (1, 2, 4, 8, 16, 16, 16)
MAX_THROTTLE_WAIT = 90
# 실행 상태를 저장하고 멈추므로 사용자가 나중에 돌아와 승인할 수 있다.
APPROVAL_TTL = timedelta(hours=24)


class BedrockConfigError(ValueError):
    """사용자에게 표시할 수 있는 설정 오류."""


@dataclass(frozen=True)
class BedrockConfig:
    project_id: str
    region: str
    model_id: str
    max_tokens: int = 1024
    connect_timeout: int = 5
    read_timeout: int = 60
    # 한 번의 모델 호출에서 SDK가 추가로 추론을 요청하지 않도록 한다.
    total_max_attempts: int = 1

    @classmethod
    def from_env(cls, *, browser: bool = False) -> "BedrockConfig":
        """오프라인 실행에는 AWS 설정이 필요 없으므로 모델 생성 시점에만 읽는다."""
        project_id = os.getenv("BEDROCK_PROJECT_ID", "").strip()
        if not re.fullmatch(r"proj_[A-Za-z0-9_-]+", project_id):
            raise BedrockConfigError(
                "BEDROCK_PROJECT_ID에 proj_로 시작하는 프로젝트 ID를 설정하세요."
            )

        key = "BEDROCK_BROWSER_MODEL_ID" if browser else "BEDROCK_MODEL_ID"
        default = "global.amazon.nova-2-lite-v1:0" if browser else "global.amazon.ergo-1.0"
        model_id = os.getenv(key, default).strip()
        if not model_id:
            raise BedrockConfigError(f"{key}가 비어 있습니다.")
        region = os.getenv("AWS_REGION", "").strip() or "ap-northeast-2"
        return cls(project_id=project_id, region=region, model_id=model_id)
