"""공용 Swagger에 노출할 라우터만 사용한다. 내부 API와 관리용 모델은 포함하지 않는다."""

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel

SCHEMA_PATH = "/_hearts/openapi.json"
DESCRIPTION = """**Authorize**에 개인 API 키 원문을 입력하세요. **Bearer**는 붙이지 않습니다.
새로고침하면 키가 지워집니다.

**GET /api/config**에서 **Try it out → Execute**로 인증을 확인하세요.
**POST /api/runs** 응답의 **run_id**로 결과를 조회하거나 실행을 취소할 수 있습니다.
Swagger에서는 SSE 결과가 실행 종료 후 한 번에 표시됩니다.

기본 예시는 **mock**입니다. **mode**를 생략하거나 **bedrock**을 선택하면 AWS 추론 비용이 발생할 수 있습니다."""


class ToolInfo(BaseModel):
    name: str
    description: str


class BrowserConfig(BaseModel):
    max_steps: int
    max_model_calls: int
    timeout: int


class Config(BaseModel):
    phone_enabled: bool = False
    memory_enabled: bool = False
    shared: bool
    web_session: bool
    developer_keys: bool
    bedrock_model: str | None
    system_prompt: str
    tools: list[ToolInfo]
    browser: BrowserConfig | None
    max_model_calls: int
    max_tool_calls: int


def developer_schema(api: APIRouter) -> dict:
    docs = FastAPI(title="Hearts Agent API", version="dev", description=DESCRIPTION)
    docs.include_router(api)
    schema = docs.openapi()
    if not schema["paths"] or not all(path.startswith("/api/") for path in schema["paths"]):
        raise ValueError("공용 API 경로를 확인하세요.")
    schema["servers"] = [{"url": "/", "description": "Hearts 공용 개발 서버"}]
    schema["components"]["securitySchemes"] = {
        "HeartsKey": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": "발급받은 개인 키 전체를 입력하세요. Bearer 접두어는 사용하지 않습니다.",
        }
    }
    schema["security"] = [{"HeartsKey": []}]
    return schema
