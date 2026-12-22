"""로컬 개발과 팀 개발 서버가 같은 Playground 화면 및 실행 API를 사용한다."""

import os
import re
import secrets
from collections.abc import Callable
from ipaddress import IPv4Address
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.contracts import Scope
from app.core.config import MAX_MODEL_CALLS, MAX_TOOL_CALLS, BedrockConfig, BedrockConfigError
from app.runtime.demo import get_schedule
from app.runtime.graph import SYSTEM_PROMPT
from app.runtime.router import router


def shared_access() -> Callable[[Request], str | None]:
    """시작할 때 설정을 검증하고, 인증 프록시가 덮어쓴 헤더만 사용한다."""
    try:
        host = str(IPv4Address(os.getenv("PLAYGROUND_HOST", "")))
    except ValueError:
        raise RuntimeError("PLAYGROUND_HOST에 공용 서버 IPv4 주소를 설정하세요.") from None
    key = os.getenv("PLAYGROUND_PROXY_KEY", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise RuntimeError("PLAYGROUND_PROXY_KEY에는 32바이트 난수의 소문자 hex 값이 필요합니다.")

    def identify(request: Request) -> str | None:
        headers = request.headers
        if headers.get("host") != host or headers.get("x-forwarded-proto") != "https":
            return None
        if not secrets.compare_digest(headers.get("x-hearts-proxy-key", "").encode(), key.encode()):
            return None
        origin = headers.get("origin")
        if (origin is not None or request.method == "POST") and origin != f"https://{host}":
            return None
        user = headers.get("x-hearts-user", "")
        return user if re.fullmatch(r"[a-zA-Z0-9._@+-]{1,128}", user) else None

    return identify


def install_playground(app: FastAPI, *, shared: bool) -> None:
    identify = shared_access() if shared else None
    if not shared:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

    # 인증된 팀원별 Scope는 실행 기록과 마찬가지로 프로세스 수명 동안 유지한다.
    scopes: dict[str, Scope] = {}

    @app.middleware("http")
    async def check_access(request: Request, call_next):
        if shared and request.scope["path"] == "/health" and request.method == "GET":
            return await call_next(request)

        if identify is not None:
            user = identify(request)
            if not user:
                return JSONResponse(
                    {"detail": "인증된 개발 서버를 통해 접속하세요."}, status_code=403
                )
        else:
            if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
                return JSONResponse({"detail": "로컬 접속만 허용합니다."}, status_code=403)
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse(
                    {"detail": "같은 출처에서만 요청할 수 있습니다."}, status_code=403
                )
            user = "local"

        if user not in scopes:
            scopes[user] = Scope(user_id=uuid4(), assistant_id=uuid4())
        request.state.scope = scopes[user]
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/config")
    async def config():
        try:
            model_id = BedrockConfig.from_env().model_id
        except BedrockConfigError:
            model_id = None
        return {
            "shared": shared,
            "bedrock_model": model_id,
            "system_prompt": SYSTEM_PROMPT,
            "tools": [{"name": get_schedule.name, "description": get_schedule.description}],
            "max_model_calls": MAX_MODEL_CALLS,
            "max_tool_calls": MAX_TOOL_CALLS,
        }

    app.include_router(router)
    app.mount("/", StaticFiles(directory=Path(__file__).with_name("web"), html=True), name="web")


app = FastAPI(title="Hearts Agent Playground")
install_playground(app, shared=False)
