"""로컬 개발과 팀 개발 서버가 같은 Playground 화면 및 실행 API를 사용한다."""

import os
import re
import secrets
from collections.abc import Callable
from contextlib import asynccontextmanager
from ipaddress import IPv4Address
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.contracts import Scope
from app.core.config import MAX_MODEL_CALLS, MAX_TOOL_CALLS, BedrockConfig, BedrockConfigError
from app.core.database import key_database
from app.core.developer_keys import authenticate, install_key_management
from app.runtime.demo import get_schedule
from app.runtime.graph import SYSTEM_PROMPT
from app.runtime.router import lifespan, router


def shared_access() -> Callable[[Request, bool], bool]:
    """시작할 때 설정을 검증하고, 인증 프록시가 덮어쓴 헤더만 사용한다."""
    try:
        host = str(IPv4Address(os.getenv("PLAYGROUND_HOST", "")))
    except ValueError:
        raise RuntimeError("PLAYGROUND_HOST에 공용 서버 IPv4 주소를 설정하세요.") from None
    key = os.getenv("PLAYGROUND_PROXY_KEY", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise RuntimeError("PLAYGROUND_PROXY_KEY에는 32바이트 난수의 소문자 hex 값이 필요합니다.")

    def trusted(request: Request, api: bool) -> bool:
        headers = request.headers
        if headers.get("host") != host or headers.get("x-forwarded-proto") != "https":
            return False
        if not secrets.compare_digest(headers.get("x-hearts-proxy-key", "").encode(), key.encode()):
            return False
        # Basic 인증은 브라우저가 자동으로 보내므로 상태 변경 요청에는 Origin도 필요하다.
        origins = headers.getlist("origin")
        if origins or (not api and request.method not in {"GET", "HEAD"}):
            return origins == [f"https://{host}"]
        return True

    return trusted


def unavailable() -> JSONResponse:
    return JSONResponse(
        {"detail": "API 키 저장소에 연결할 수 없습니다."},
        status_code=503,
        headers={"Cache-Control": "no-store"},
    )


def install_playground(app: FastAPI, *, shared: bool) -> None:
    trusted = shared_access() if shared else None
    engine = key_database() if shared else None
    admin = os.getenv("DEVELOPER_KEYS_ADMIN", "").strip() if engine is not None else ""
    if engine is not None:
        if admin:
            install_key_management(app, engine)

        @app.exception_handler(SQLAlchemyError)
        async def database_error(request: Request, exc: SQLAlchemyError):
            return unavailable()

    if not shared:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

    # 인증된 팀원별 Scope는 실행 기록과 마찬가지로 프로세스 수명 동안 유지한다.
    scopes: dict[tuple[bool, str], Scope] = {}

    @app.middleware("http")
    async def check_access(request: Request, call_next):
        if shared and request.scope["path"] == "/health" and request.method == "GET":
            return await call_next(request)

        api = request.scope["path"].startswith("/api/")
        if trusted is not None:
            if not trusted(request, api):
                return JSONResponse({"detail": "인증 프록시를 확인하세요."}, status_code=403)
            if api:
                if engine is None:
                    return JSONResponse({"detail": "Not Found"}, status_code=404)
                try:
                    user = await run_in_threadpool(
                        authenticate, engine, request.headers.getlist("x-api-key")
                    )
                except SQLAlchemyError:
                    return unavailable()
                if user is None:
                    return JSONResponse(
                        {"detail": "유효한 API 키가 필요합니다."},
                        status_code=401,
                        headers={"Cache-Control": "no-store", "WWW-Authenticate": "ApiKey"},
                    )
            else:
                user = request.headers.get("x-hearts-user", "")
                if not re.fullmatch(r"[a-zA-Z0-9._@+-]{1,128}", user):
                    return JSONResponse({"detail": "팀원 인증이 필요합니다."}, status_code=403)
        else:
            if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
                return JSONResponse({"detail": "로컬 접속만 허용합니다."}, status_code=403)
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse(
                    {"detail": "같은 출처에서만 요청할 수 있습니다."}, status_code=403
                )
            user = "local"

        # 키 교체 후에도 같은 개발자의 API 기록은 유지하고 웹 기록과는 분리한다.
        identity = (api, user)
        if identity not in scopes:
            scopes[identity] = Scope(user_id=uuid4(), assistant_id=uuid4())
        request.state.can_manage_keys = bool(admin) and not api and user == admin
        request.state.scope = scopes[identity]
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    endpoints = APIRouter()

    @endpoints.get("/config")
    async def config(request: Request):
        try:
            model_id = BedrockConfig.from_env().model_id
        except BedrockConfigError:
            model_id = None
        return {
            "shared": shared,
            "developer_keys": request.state.can_manage_keys,
            "bedrock_model": model_id,
            "system_prompt": SYSTEM_PROMPT,
            "tools": [{"name": get_schedule.name, "description": get_schedule.description}],
            "max_model_calls": MAX_MODEL_CALLS,
            "max_tool_calls": MAX_TOOL_CALLS,
        }

    endpoints.include_router(router)

    # 두 경로가 동일한 실행 개수 제한과 종료 처리를 공유한다.
    @asynccontextmanager
    async def playground_lifespan(app: FastAPI):
        try:
            async with lifespan(app) as state:
                yield state
        finally:
            if engine is not None:
                await run_in_threadpool(engine.dispose)

    routes = APIRouter(lifespan=playground_lifespan)
    routes.include_router(endpoints)
    if engine is not None:
        routes.include_router(endpoints, prefix="/api")
    app.include_router(routes)
    app.mount("/", StaticFiles(directory=Path(__file__).with_name("web"), html=True), name="web")


app = FastAPI(title="Hearts Agent Playground")
install_playground(app, shared=False)
