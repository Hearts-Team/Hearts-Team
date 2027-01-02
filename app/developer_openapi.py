"""공용 Swagger에 노출할 라우터만 사용한다. 내부 API와 관리용 모델은 포함하지 않는다."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel, Field

from app.contracts.inbox import InboxConfig
from app.contracts.mobile_use import MobileConfig

SCHEMA_PATH = "/_hearts/openapi.json"
DESCRIPTION = """**Authorize**에 개인 API 키 원문을 입력하세요. **Bearer**는 붙이지 않습니다.
새로고침하면 키가 지워집니다.

**GET /api/config**에서 **Try it out → Execute**로 인증을 확인하세요.
**GET /api/runs/usage**에서 현재 키의 웹·API 사용량과 캐시 반영 예상 비용을 조회합니다.
**POST /api/runs** 응답의 **run_id**로 결과를 조회하거나 실행을 취소할 수 있습니다.
Swagger에서는 SSE 결과가 실행 종료 후 한 번에 표시됩니다.
실행 상태가 **waiting_clarification**이면 GET으로 질문을 확인하고 **/answer**로 답하세요.
**waiting_approval**은 별도의 **/decision**에서 승인 또는 거절합니다.

기본 예시는 서버 모델로 본인의 일정을 조회합니다. 외부 전송 없는 연결 시험에만 **mode**를 **mock**으로 지정하세요.
**GET /api/config**의 **default_mode**와 **openai_model** 또는 **bedrock_model**을 확인하세요.
**openai_auto**가 참이면 OpenAI 모드에서 작업별로 Luna와 Terra를 선택합니다.
모델을 호출하면 질문과 도구 결과가 선택한 제공자(OpenAI 또는 Bedrock)에게 전송됩니다. 브라우저 판단에는 AWS를 사용합니다.
실제 모델을 호출하면 비용이 발생할 수 있습니다."""


class ToolInfo(BaseModel):
    name: str
    description: str


class BrowserConfig(BaseModel):
    max_steps: int
    max_model_calls: int
    timeout: int


class BookingConfig(BaseModel):
    proposals: bool = False
    inquiry: bool = False
    demo_notices: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="이 계정에서 Android 문자 대신 시연용 검진 알림을 받는지",
    )
    push_platforms: list[Literal["ios", "android"]] = []


class MemoryConfig(BaseModel):
    answers: bool = Field(default=False, description="오늘의 친해지기 답을 기억에 저장할 수 있는지")
    proposals: bool = Field(default=False, description="기억으로 만든 제안을 조회할 수 있는지")


class Config(BaseModel):
    inbox: InboxConfig | None = Field(default=None, exclude_if=lambda value: value is None)
    booking: BookingConfig = BookingConfig()
    phone_enabled: bool = False
    memory_enabled: bool = False
    memory: MemoryConfig = MemoryConfig()
    location_requests: bool = Field(
        default=False,
        description="true이면 실행을 시작할 때 location과 can_show_map을 보낼 수 있고 "
        "location_request에 POST /api/runs/{run_id}/location으로 답합니다.",
    )
    parcel_tracking: bool = Field(
        default=False,
        description="true이면 POST /api/parcels/lookup으로 배송 상태를 조회할 수 있습니다.",
    )
    continues_runs: bool = Field(
        default=False, description="실행을 시작할 때 previous_run_id를 받을 수 있는지"
    )
    user_id: UUID = Field(
        description="개인 API 키를 새로 받아도 바뀌지 않는 내 식별자. 앱이 기기에 둔 설정을 이어 쓸 때 사용합니다."
    )
    shared: bool
    web_session: bool
    developer_keys: bool
    default_mode: Literal["openai", "bedrock"]
    openai_model: str | None
    openai_auto: bool = False
    bedrock_model: str | None
    system_prompt: str
    tools: list[ToolInfo]
    mobile_use: MobileConfig | None = Field(default=None, exclude_if=lambda value: value is None)
    browser: BrowserConfig | None
    max_model_calls: int
    max_tool_calls: int


def developer_schema(api: APIRouter) -> dict:
    docs = FastAPI(title="Iris Agent API", version="dev", description=DESCRIPTION)
    docs.include_router(api)
    schema = docs.openapi()
    if not schema["paths"] or not all(path.startswith("/api/") for path in schema["paths"]):
        raise ValueError("공용 API 경로를 확인하세요.")
    schema["servers"] = [{"url": "/", "description": "Iris 공용 개발 서버"}]
    schema["components"]["securitySchemes"] = {
        "IrisKey": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "발급받은 개인 키 전체를 입력하세요. Bearer 접두어는 사용하지 않습니다.",
        }
    }
    schema["security"] = [{"IrisKey": []}]
    for path, method in (
        ("/api/runs", "post"),
        ("/api/runs/{run_id}", "get"),
        ("/api/runs/{run_id}/cancel", "post"),
        ("/api/runs/{run_id}/mobile", "post"),
        ("/api/runs/{run_id}/steer", "post"),
    ):
        if operation := schema["paths"].get(path, {}).get(method):
            operation.setdefault("parameters", []).append(
                {
                    "name": "X-Mobile-Token",
                    "in": "header",
                    "required": path.endswith(("/mobile", "/steer")),
                    "description": "모바일 실행에서만 필요합니다. 실행마다 기기가 새로 만든 UUID를 사용합니다.",
                    "schema": {"type": "string", "format": "uuid"},
                }
            )
    return schema
