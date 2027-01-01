"""Agent Loop의 공통 한도와 모델 실행 설정."""

import os
import re
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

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
APPROVAL_TTL = timedelta(minutes=30)
CLARIFICATION_TTL = timedelta(minutes=30)
# 앱이 화면에 떠 있을 때 위치를 한 번 읽어 보내는 시간. 지나면 지역을 묻는다.
LOCATION_TTL = timedelta(seconds=20)
# 마지막 저장부터 복구에 쓸 실행과 통화 기록을 보관한다. 입력 대기보다 길어야 한다.
RUNTIME_RETENTION_MINUTES = 2 * 60
MAX_CLARIFICATIONS = 3
OPENAI_MODEL_ID = "gpt-6.1-terra"
LUNA_MODEL_ID = "gpt-6-luna"
BedrockPreset = Literal["ergo", "nova"]
BEDROCK_PRESETS: dict[BedrockPreset, str] = {
    "ergo": "global.amazon.ergo-1.0",
    "nova": "global.amazon.nova-2-lite-v1:0",
}


def bedrock_preset() -> BedrockPreset | None:
    """OpenAI가 기본일 때 명시적인 Bedrock 요청은 기존 BEDROCK_MODEL_ID를 따른다."""
    choice = os.getenv("HEARTS_MAIN_MODEL", "openai").strip().lower()
    if choice in ("openai", "luna", "auto"):
        return None
    if choice in ("ergo", "nova"):
        return choice
    raise ValueError("HEARTS_MAIN_MODEL에는 openai, luna, auto, ergo, nova 중 하나를 지정하세요.")


def automatic_routing() -> bool:
    return os.getenv("HEARTS_MAIN_MODEL", "").strip().lower() == "auto"


def openai_model_id() -> str:
    return (
        LUNA_MODEL_ID
        if os.getenv("HEARTS_MAIN_MODEL", "").strip().lower() in ("luna", "auto")
        else OPENAI_MODEL_ID
    )


def default_mode() -> Literal["openai", "bedrock"]:
    return "bedrock" if bedrock_preset() else "openai"


class OpenAIConfigError(ValueError):
    """사용자에게 표시할 수 있는 설정 오류."""


def openai_api_key() -> str:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    if not key:
        raise OpenAIConfigError("서버에 OPENAI_API_KEY를 설정하세요.")
    return key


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
    def from_env(
        cls,
        *,
        browser: bool = False,
        preset: BedrockPreset | None = None,
        model_id: str | None = None,
    ) -> "BedrockConfig":
        """오프라인 실행에는 AWS 설정이 필요 없으므로 모델 생성 시점에만 읽는다."""
        project_id = os.getenv("BEDROCK_PROJECT_ID", "").strip()
        if not re.fullmatch(r"proj_[A-Za-z0-9_-]+", project_id):
            raise BedrockConfigError(
                "BEDROCK_PROJECT_ID에 proj_로 시작하는 프로젝트 ID를 설정하세요."
            )

        if model_id is not None:
            if not model_id:
                raise BedrockConfigError("Bedrock 모델 ID가 비어 있습니다.")
        elif preset and not browser:
            model_id = BEDROCK_PRESETS[preset]
        else:
            key = "BEDROCK_BROWSER_MODEL_ID" if browser else "BEDROCK_MODEL_ID"
            default = BEDROCK_PRESETS["nova" if browser else "ergo"]
            model_id = os.getenv(key, default).strip()
            if not model_id:
                raise BedrockConfigError(f"{key}가 비어 있습니다.")
        region = os.getenv("AWS_REGION", "").strip() or "ap-northeast-2"
        return cls(project_id=project_id, region=region, model_id=model_id)


class ModelRole(StrEnum):
    AGENT = "agent"
    CHAT = "chat"
    TOOL_SELECT = "tool_select"
    ANSWER = "answer"
    REASON = "reason"
    SYNTHESIZE = "synthesize"
    MEMORY_SELECT = "memory_select"
    MEMORY_EXTRACT = "memory_extract"
    BROWSER_PLAN = "browser_plan"
    MOBILE_PLAN = "mobile_plan"
    MAIL_CLASSIFY = "mail_classify"
    MAIL_GROUP = "mail_group"
    MAIL_COMPARE = "mail_compare"
    MAIL_SUMMARY = "mail_summary"
    PHONE_DRAFT = "phone_draft"
    PROPOSE = "propose"
    NOTICE_READ = "notice_read"


MAIL_ROLES = frozenset(role for role in ModelRole if role.value.startswith("mail_"))
type ModelChoice = Literal["openai", "luna", "ergo", "nova"]
type GatewayPolicy = Literal["auto", "luna", "terra", "hybrid"]


class ModelRoutes(BaseModel):
    """자격 증명을 제외한 실행 시작 시점의 선택. 재개할 때 환경을 다시 해석하지 않는다."""

    model_config = ConfigDict(frozen=True)
    main: str
    main_openai: bool
    browser: str
    mail: str
    overrides: dict[ModelRole, ModelChoice] = Field(default_factory=dict)
    # 기존 체크포인트에 없던 정책을 재개 시 소급 적용하지 않는다.
    automatic: bool = False
    # 서버 기본값과 같은 모델을 직접 골라도 재접수와 화면 복원에서는 두 요청을 구분한다.
    llm_gateway: GatewayPolicy | None = Field(default=None, exclude_if=lambda v: v is None)

    @classmethod
    def load(
        cls,
        mode: str | None = None,
        *,
        legacy: bool = False,
        llm_gateway: GatewayPolicy | None = None,
    ) -> "ModelRoutes":
        mode = mode or bedrock_preset() or "openai"
        if llm_gateway is not None and (mode != "openai" or legacy):
            raise ValueError("새 OpenAI 실행에서만 Gateway 정책을 선택할 수 있습니다.")
        bedrock = os.getenv("BEDROCK_MODEL_ID", BEDROCK_PRESETS["ergo"]).strip()
        browser = os.getenv("BEDROCK_BROWSER_MODEL_ID", BEDROCK_PRESETS["nova"]).strip()
        if llm_gateway is not None:
            main = OPENAI_MODEL_ID if llm_gateway == "terra" else LUNA_MODEL_ID
        elif mode == "openai":
            main = OPENAI_MODEL_ID if legacy else openai_model_id()
        elif mode == "bedrock":
            main = bedrock
        elif mode == "mock":
            main = "mock"
        elif mode in BEDROCK_PRESETS:
            main = BEDROCK_PRESETS[mode]
        else:
            raise ValueError("알 수 없는 모델 모드입니다.")
        raw = os.getenv("HEARTS_LLM_MODELS", "").strip()
        try:
            overrides = (
                TypeAdapter(dict[ModelRole, ModelChoice]).validate_json(raw)
                if raw and not legacy and mode != "mock"
                else {}
            )
        except ValidationError:
            raise ValueError("HEARTS_LLM_MODELS의 역할 또는 모델 설정을 확인하세요.") from None
        if ModelRole.AGENT in overrides:
            raise ValueError("agent는 HEARTS_MAIN_MODEL로 지정하세요.")
        automatic = (
            llm_gateway == "auto"
            if llm_gateway is not None
            else mode == "openai" and not legacy and automatic_routing()
        )
        if llm_gateway == "hybrid" and overrides.setdefault(ModelRole.REASON, "openai") != "openai":
            raise ValueError("혼합 정책의 심층 계획은 openai로 고정됩니다.")
        if automatic:
            # 상위 대화의 추론·종합은 고정하고, 나머지 전문 역할은 명시한 모델을 우선한다.
            for role in (ModelRole.REASON, ModelRole.SYNTHESIZE):
                if overrides.setdefault(role, "openai") != "openai":
                    raise ValueError(f"auto의 {role} 모델은 openai로 고정됩니다.")
            for role in (
                ModelRole.MEMORY_SELECT,
                ModelRole.MEMORY_EXTRACT,
                ModelRole.MOBILE_PLAN,
                ModelRole.PHONE_DRAFT,
                ModelRole.PROPOSE,
                ModelRole.NOTICE_READ,
            ):
                overrides.setdefault(role, "openai")
            for role in (
                ModelRole.CHAT,
                ModelRole.TOOL_SELECT,
                ModelRole.ANSWER,
                ModelRole.PHONE_DRAFT,
            ):
                if overrides.get(role, "luna") not in ("luna", "openai"):
                    raise ValueError(f"auto의 {role} 모델은 openai 또는 luna만 가능합니다.")
        return cls(
            automatic=automatic,
            llm_gateway=llm_gateway,
            main=main,
            main_openai=mode == "openai",
            browser=browser,
            mail=bedrock,
            overrides=overrides,
        )

    def uses_openai(self, role: ModelRole) -> bool:
        # BEDROCK_*_MODEL_ID의 값으로 제공자를 바꾸지 않는다.
        if choice := self.overrides.get(role):
            return choice in ("openai", "luna")
        return self.main_openai and role != ModelRole.BROWSER_PLAN and role not in MAIL_ROLES

    def select(self, role: ModelRole) -> str:
        if self.main == "mock":
            return "mock"
        if choice := self.overrides.get(role):
            return {"openai": OPENAI_MODEL_ID, "luna": LUNA_MODEL_ID, **BEDROCK_PRESETS}[choice]
        if role == ModelRole.BROWSER_PLAN:
            return self.browser
        if role in MAIL_ROLES:
            return self.mail
        return self.main
