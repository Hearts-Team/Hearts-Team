"""개발 전용 진입점. 배포용 app.main:app에는 실행 API를 등록하지 않는다."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.core.config import MAX_MODEL_CALLS, MAX_TOOL_CALLS, BedrockConfig, BedrockConfigError
from app.runtime.demo import get_schedule
from app.runtime.graph import SYSTEM_PROMPT
from app.runtime.router import router

app = FastAPI(title="Hearts Agent Playground")
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])
app.include_router(router)


@app.middleware("http")
async def local_only(request: Request, call_next):
    origin = request.headers.get("origin")
    if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        return JSONResponse({"detail": "로컬 접속만 허용합니다."}, status_code=403)
    if origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse({"detail": "같은 출처에서만 요청할 수 있습니다."}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/config")
async def config():
    try:
        model_id = BedrockConfig.from_env().model_id
    except BedrockConfigError:
        model_id = None
    return {
        "bedrock_model": model_id,
        "system_prompt": SYSTEM_PROMPT,
        "tools": [{"name": get_schedule.name, "description": get_schedule.description}],
        "max_model_calls": MAX_MODEL_CALLS,
        "max_tool_calls": MAX_TOOL_CALLS,
    }


app.mount("/", StaticFiles(directory=Path(__file__).with_name("web"), html=True), name="web")
