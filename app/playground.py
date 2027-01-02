"""로컬 개발과 팀 개발 서버가 같은 Playground 화면 및 실행 API를 사용한다."""

import asyncio
import os
import re
import secrets
from collections import Counter
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from functools import cache
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid5

import httpx
from fastapi import APIRouter, Body, FastAPI, HTTPException, Request, WebSocket
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, SecretStr
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import HTTPConnection

from app.contracts import Scope
from app.contracts.files import FileSupport
from app.contracts.interfaces import WidgetProvider
from app.contracts.mobile_use import MobileConfig
from app.core import dashboard_access, dashboard_aws
from app.core.config import (
    BROWSER_TIMEOUT,
    MAX_BROWSER_MODEL_CALLS,
    MAX_BROWSER_STEPS,
    MAX_MODEL_CALLS,
    MAX_TOOL_CALLS,
    BedrockConfig,
    BedrockConfigError,
    ModelRole,
    ModelRoutes,
    automatic_routing,
    bedrock_preset,
    default_mode,
    openai_model_id,
)
from app.core.database import key_database
from app.core.developer_keys import (
    KeyPeople,
    authenticate,
    install_key_management,
    install_team_usage,
    personal_usage,
    session_owner,
)
from app.core.key_usage import usage_id
from app.core.logging import log_key_id
from app.core.playground_sessions import PlaygroundSessions
from app.core.server_logging import protect_server_logs
from app.dashboard_accounts import install_accounts
from app.developer_openapi import SCHEMA_PATH, developer_schema
from app.developer_openapi import Config as ServerConfig
from app.integration import gmail_connection, gmail_mail, google_login, parcels, social_login
from app.integration.connectors import kakao_local, schedule, sweettracker
from app.integration.connectors import search as search_provider
from app.integration.connectors.kat import RESULT_PATH, KatClient, KatSettings
from app.interaction import (
    account,
    agenda,
    ai_consent,
    answer_reports,
    booking,
    inbox,
    nearby,
    phone,
    web_search,
)
from app.interaction.ai_consent import Consent as ExternalConsent
from app.interaction.booking_partner import Partner
from app.interaction.computer_use import transport
from app.interaction.computer_use.agent import WEB_DESCRIPTION
from app.interaction.router import widget_router
from app.interaction.widget_provider import IrisWidgets
from app.memory import conversation
from app.memory.router import router as memory_router
from app.proactivity.mail_run import MailRuns
from app.proactivity.memory_proposals import MemoryProposals
from app.proactivity.router import router as proposal_router
from app.runtime import file_api, kat_phone, mobile, mock_phone, planner
from app.runtime import match as first_match
from app.runtime.check_requests import CheckProviders
from app.runtime.checkpoint import RuntimeStore
from app.runtime.clarification import QUESTION_RULES, ask_user
from app.runtime.demo import get_schedule
from app.runtime.graph import ACTION_PROMPTS, READ_PROMPTS
from app.runtime.router import (
    check_router,
    dashboard_router,
    lifespan,
    mobile_router,
    prepare_read,
    router,
    start_gateway,
    start_queue,
    start_read,
    start_tools,
    submit_read,
)
from app.websocket_v1 import PROTOCOL
from app.websocket_v1.control import CommandBook
from app.websocket_v1.playground import android_timeline, follow_run, timeline

WEB = Path(__file__).with_name("web")
SCOPES = UUID("7d0f5c1e-5a0b-4f0e-9b57-3c1d6d1f2a84")
PUBLIC_ASSETS = {"/style.css", "/heart.svg", "/mascot.svg", "/login.js", "/playground.js"}

# 공개 가입한 계정의 소유자 이름은 이 접두사로 시작한다.
SIGNUP_PREFIXES = (google_login.PUBLIC_PREFIX, *social_login.PUBLIC_PREFIXES)


class Config(ServerConfig):
    ai_consent: ExternalConsent | None = Field(default=None, exclude_if=lambda value: value is None)
    match: dict[str, int | bool] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    android_7b: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    attachments: FileSupport | None = Field(
        default=None, description="채팅에 파일을 첨부할 수 있는 한도. null이면 보낼 수 없습니다."
    )


class WebConfig(Config):
    team_usage: bool
    read_tools: dict[str, bool]
    runtime_7a: bool
    runtime_read_receipts: bool
    browser_sessions: bool
    mock_phone: bool
    kat_phone: bool


def shared_access() -> Callable[[HTTPConnection, bool], bool]:
    """시작할 때 설정을 검증하고, 인증 프록시가 덮어쓴 헤더만 사용한다."""
    try:
        host = str(IPv4Address(os.getenv("PLAYGROUND_HOST", "")))
    except ValueError:
        raise RuntimeError("PLAYGROUND_HOST에 공용 서버 IPv4 주소를 설정하세요.") from None
    key = os.getenv("PLAYGROUND_PROXY_KEY", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise RuntimeError("PLAYGROUND_PROXY_KEY에는 32바이트 난수의 소문자 hex 값이 필요합니다.")

    def trusted(request: HTTPConnection, api: bool) -> bool:
        headers = request.headers
        if headers.get("host") != host or headers.get("x-forwarded-proto") != "https":
            return False
        if not secrets.compare_digest(headers.get("x-hearts-proxy-key", "").encode(), key.encode()):
            return False
        # Basic 인증과 세션 쿠키는 브라우저가 자동으로 보내므로 상태 변경 요청에는 Origin도 필요하다.
        origins = headers.getlist("origin")
        if origins or (not api and request.scope.get("method") not in {"GET", "HEAD"}):
            return origins == [f"https://{host}"]
        return True

    return trusted


def scope_for(kind: str, owner: str) -> Scope:
    """재시작 후에도 같은 사용자가 자신의 실행과 통화를 찾도록 항상 같은 값을 만든다."""
    return Scope(
        user_id=uuid5(SCOPES, f"user:{kind}:{owner}"),
        assistant_id=uuid5(SCOPES, f"assistant:{kind}:{owner}"),
    )


def unavailable() -> JSONResponse:
    return JSONResponse(
        {"detail": "API 키 저장소에 연결할 수 없습니다."},
        status_code=503,
        headers={"Cache-Control": "no-store"},
    )


def install_openai_key(routes: APIRouter) -> None:
    """로컬 화면에서 받은 키를 이 프로세스의 환경 변수에만 둔다. 서버를 끄면 사라진다."""

    @routes.put("/openai-key", status_code=204, include_in_schema=False)
    async def save(key: Annotated[SecretStr, Body(embed=True)]) -> None:
        value = key.get_secret_value().strip()
        if not re.fullmatch(r"sk-[A-Za-z0-9_-]{10,500}", value):
            raise HTTPException(422, "sk-로 시작하는 OpenAI API 키 전체를 입력하세요.")
        os.environ["OPENAI_API_KEY"] = value

    @routes.delete("/openai-key", status_code=204, include_in_schema=False)
    async def remove() -> None:
        os.environ.pop("OPENAI_API_KEY", None)


def install_playground(
    app: FastAPI,
    *,
    shared: bool,
    check_providers: CheckProviders | None = None,
    widget_provider: WidgetProvider | None = None,
) -> None:
    protect_server_logs()
    app.state.shared = shared
    settings = KatSettings.from_env()
    app.state.phone = phone.PhoneService(KatClient(settings)) if settings else None
    app.state.parcels = parcels.Parcels()
    if settings and settings.result_url:
        app.post(RESULT_PATH, include_in_schema=False)(app.state.phone.receive)
    trusted = shared_access() if shared else None
    dashboard = dashboard_access.DashboardAccess() if shared else None
    engine = key_database() if shared else None
    cluster = getattr(app.state, "cluster", None)
    if cluster and engine is None:
        raise RuntimeError("분리 실행에는 공용 로그인 DB가 필요합니다.")
    app.state.person_of = KeyPeople(engine) if engine is not None else None
    admin = os.getenv("DEVELOPER_KEYS_ADMIN", "").strip() if engine is not None else ""
    team_usage_key_id = os.getenv("HEARTS_TEAM_USAGE_KEY_ID", "").strip().lower()
    android_all = os.getenv("HEARTS_ANDROID_7A_ALL") == "1"
    android_queue_user = os.getenv("HEARTS_ANDROID_7A_USER_ID", "").strip().lower()
    android_socket_user = os.getenv("HEARTS_ANDROID_7B_USER_ID", "").strip().lower()
    android_decision_all = android_all and os.getenv("HEARTS_ANDROID_7C_ALL") == "1"
    android_decision_user = os.getenv("HEARTS_ANDROID_7C_USER_ID", "").strip().lower()
    android_gateway_user = os.getenv("HEARTS_ANDROID_GATEWAY_USER_ID", "").strip().lower()
    android_gateway = os.getenv("HEARTS_ANDROID_GATEWAY_POLICY", "").strip().lower()
    # 전체 적용 시 한 계정에만 지정한 고정 모델을 다른 사용자에게 전파하지 않는다.
    if android_all:
        android_gateway = "auto"
    elif android_gateway_user != android_queue_user or android_gateway not in (
        "auto",
        "luna",
        "terra",
    ):
        android_gateway = None
    if engine is not None:
        install_team_usage(app, engine)
        install_accounts(app, engine, scope_for)
        if admin:
            install_key_management(app, engine)
        if admin or (dashboard and dashboard.keys is not None):
            app.include_router(answer_reports.admin)
        app.include_router(dashboard_aws.router)
        app.include_router(dashboard_router)

        @app.exception_handler(SQLAlchemyError)
        async def database_error(request: Request, exc: SQLAlchemyError):
            return unavailable()

    accounts = account.AccountAccess()
    google = google_login.GoogleLogin.from_env() if engine is not None else None
    if google is not None:
        app.include_router(
            google_login.login_router(google, engine, google_login.google_signing_key())
        )

    social_paths = set()
    if engine is not None:
        for auth_router in social_login.configured(engine):
            app.include_router(auth_router)
            social_paths.update((auth_router.prefix, auth_router.prefix + "/nonce"))
    mail_trial = gmail_mail.trial_settings()
    app.state.gmail = gmail_connection.from_env() if engine is not None else None
    app.state.gmail_mail = None
    if engine is not None:
        app.state.gmail_mail = gmail_mail.from_env(
            app.state.gmail, google_login.google_signing_key()
        )
        gmail_mail.install_recent(app)
    if app.state.gmail_mail:
        app.post(gmail_mail.PUSH_PATH, include_in_schema=False)(gmail_mail.push)

    if not shared:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])

    @app.exception_handler(RequestValidationError)
    async def private_input(request: Request, exc: RequestValidationError):
        if request.url.path in (
            "/api/answer-reports",
            "/runs/records/search",
            "/api/runs/records/search",
            "/api/account",
            "/api/runs/ai-consent",
            "/runs/read",
            "/runs/tools",
            "/runs/gateway",
            "/runs/queue",
            "/runs/queue/prepare",
            "/runs/queue/submit",
            "/runs/status",
            "/api/runs/status",
        ):
            return JSONResponse({"detail": "요청 형식을 확인하세요."}, status_code=422)
        if request.url.path.startswith("/runs/queue/phone-kat"):
            return JSONResponse({"detail": "실제 전화 입력을 확인하세요."}, status_code=422)
        if request.url.path.startswith("/runs/queue/phone"):
            return JSONResponse({"detail": "모의 전화 입력을 확인하세요."}, status_code=422)
        if request.url.path.startswith("/api/auth/"):
            return JSONResponse({"detail": "로그인 입력을 확인하세요."}, status_code=422)
        if request.url.path == gmail_connection.PATH:
            # 기본 응답에는 거절한 입력, 곧 인증 코드가 들어간다.
            return JSONResponse({"detail": "Gmail 연결 요청을 확인하세요."}, status_code=422)
        if request.url.path.startswith("/api/runs/inbox"):
            return JSONResponse({"detail": "제안이나 사진의 형식을 확인하세요."}, status_code=422)
        if request.url.path.startswith(
            ("/api/calendar/events", "/api/devices/", "/api/notifications", "/api/proposals/")
        ):
            return JSONResponse(
                {"detail": "일정·알림·제안 또는 기기 입력을 확인하세요."}, status_code=422
            )
        if request.url.path.startswith(file_api.UPLOAD_PATHS):
            if request.method == "POST" and request.url.path in file_api.UPLOAD_PATHS:
                file_api.record_upload_refusal(request, 422)
            return JSONResponse({"detail": "첨부 파일의 번호를 확인하세요."}, status_code=422)
        if request.url.path.startswith("/api/runs/match"):
            return JSONResponse({"detail": "첫 대화 입력을 확인하세요."}, status_code=422)
        if request.url.path.startswith(("/runs/memory", "/api/runs/memory")):
            # 기본 응답에는 사용자가 쓴 글이 들어간다.
            return JSONResponse(
                {"detail": "기억 요청의 형식을 확인하세요. 글은 1~4,000자로 입력해 주세요."},
                status_code=422,
            )
        return await request_validation_exception_handler(request, exc)

    sessions = PlaygroundSessions()
    sockets: Counter[Scope] = Counter()

    def android_subscription(connection: HTTPConnection, scope: Scope) -> bool:
        return (
            str(scope.user_id) == android_socket_user
            and (android_all or android_socket_user == android_queue_user)
            and connection.headers.getlist("x-hearts-platform") == ["android"]
            and "x-mobile-token" not in connection.headers
        )

    async def session_user(request: HTTPConnection, key_id: UUID | None) -> str | None:
        if engine is None or key_id is None or sessions.key_id(request) != key_id:
            return None
        owner = await run_in_threadpool(session_owner, engine, key_id)
        return owner if sessions.key_id(request) == key_id else None

    async def shared_request(request: Request, call_next):
        path = request.url.path
        api = path.startswith("/api/")
        if not trusted(request, api):
            return JSONResponse({"detail": "인증 프록시를 확인하세요."}, status_code=403)
        if (path in PUBLIC_ASSETS or path == SCHEMA_PATH) and request.method in {"GET", "HEAD"}:
            return await call_next(request)

        # A first installation can choose a face before signing in. Never expose user state here.
        if path == "/api/runs/match/capabilities" and request.method == "GET":
            if first_match.enabled() and os.getenv("HEARTS_MATCH_USER_ID") == "all":
                return JSONResponse(first_match.SUPPORT)
            return JSONResponse({"detail": "사용할 수 없어요."}, status_code=404)
        if path == "/logout" and request.method == "POST":
            return sessions.logout(request)
        if request.method == "POST" and path in social_paths:
            return await call_next(request)
        if google is not None and path == google_login.PATH and request.method == "POST":
            # 키가 없는 앱이 키를 받는 경로다. Google ID 토큰은 경로 안에서 확인한다.
            return await call_next(request)
        key_id = None
        if api or (path == "/login" and request.method == "POST"):
            if engine is None:
                return JSONResponse({"detail": "키 인증이 설정되지 않았습니다."}, status_code=404)
            key = await run_in_threadpool(
                authenticate, engine, request.headers.getlist("x-api-key")
            )
            if key is None:
                return JSONResponse(
                    {"detail": "유효한 API 키가 필요합니다."},
                    status_code=401,
                    headers={"WWW-Authenticate": "ApiKey"},
                )
            if not api:
                return sessions.login(request, key.id)
            request.state.log_key_id = log_key_id(key.id)
            request.state.usage_key_id = usage_id(key.id)
            request.state.mobile_api = True
            identity = ("api", key.owner)
        elif user := request.headers.get("x-hearts-user"):
            # Nginx는 Basic 인증을 거친 경로에만 이 헤더를 설정한다.
            if not re.fullmatch(r"[a-zA-Z0-9._@+-]{1,128}", user):
                return JSONResponse({"detail": "팀원 인증이 필요합니다."}, status_code=403)
            identity = ("basic", user)
        else:
            if path.startswith("/developer/keys") or engine is None:
                return JSONResponse({"detail": "팀원 인증이 필요합니다."}, status_code=403)
            key_id = sessions.key_id(request)
            owner = await session_user(request, key_id)
            if owner is None:
                if path in {"/", "/index.html"} and request.method in {"GET", "HEAD"}:
                    return FileResponse(WEB / "login.html")
                return JSONResponse({"detail": "다시 로그인해 주세요."}, status_code=401)
            request.state.log_key_id = log_key_id(key_id)
            request.state.usage_key_id = usage_id(key_id)
            identity = ("session", owner)
        if identity[0] == "basic":
            return await authenticated(request, call_next, identity, session_key_id=key_id)
        closing = path == "/api/account" and request.method == "DELETE"
        try:
            with accounts.enter(identity[1], closing):
                if app.state.phone:
                    app.state.phone.share_dial_limit(
                        scope_for("api", identity[1]), scope_for("session", identity[1])
                    )
                if closing:
                    request.state.account_owner = identity[1]
                    request.state.web_scope = scope_for("session", identity[1])
                return await authenticated(request, call_next, identity, session_key_id=key_id)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    async def account_choice(connection, owner: str):
        # 앱과 쿠키 세션의 대화는 분리하되 같은 키 소유자의 외부 전송 선택은 하나다.
        store = connection.state.storage.store
        if not isinstance(store, RuntimeStore) and not owner.startswith(SIGNUP_PREFIXES):
            return None  # DB 없이 쓰는 팀 테스트 서버
        return await ai_consent.state(store, scope_for("api", owner))

    async def permitted(connection, owner: str) -> bool:
        choice = await account_choice(connection, owner)
        # 구버전은 계정 선택 전까지 기존 기기 동의를 사용한다. 철회 후에는 예외가 없다.
        legacy = "x-iris-ai-consent" not in connection.headers
        if choice is None:
            return legacy
        return choice.agreed or (legacy and choice.revision == 0)

    async def authenticated(
        request: Request,
        call_next,
        identity: tuple[str, str],
        *,
        session_key_id: UUID | None = None,
    ):
        # 키 소유자와 Basic 관리자의 이름이 같아도 권한과 실행 기록은 분리한다.
        request.state.can_manage_keys = bool(admin) and identity == ("basic", admin)
        request.state.can_view_metrics = not identity[1].startswith(SIGNUP_PREFIXES)
        request.state.web_session = identity[0] == "session"
        # 유효성을 확인한 로그인 키 하나만 허용한다. 같은 소유자의 다른 키에는 상속하지 않는다.
        request.state.can_view_team_usage = (
            request.state.web_session
            and session_key_id is not None
            and str(session_key_id) == team_usage_key_id
        )
        request.state.scope = scope_for(*identity)
        # 인증된 API 사용자만 대상이다. 플랫폼과 일반 채팅 형식은 실행 접수 시 확인한다.
        request.state.android_queue = identity[0] == "api" and (
            android_all or str(request.state.scope.user_id) == android_queue_user
        )
        request.state.android_7b = identity[0] == "api" and android_subscription(
            request, request.state.scope
        )
        request.state.android_gateway = android_gateway if request.state.android_queue else None
        # 7a와 7c를 모두 전체 적용한 경우에만 단일 계정 밖으로 확대한다.
        request.state.android_decision = request.state.android_queue and (
            android_decision_all or str(request.state.scope.user_id) == android_decision_user
        )
        # 앱에서 연결한 Gmail은 API 소유 범위에 있다. 같은 키로 로그인한 웹 화면은 조회에만 쓴다.
        request.state.app_scope = (
            scope_for("api", identity[1]) if request.state.web_session else None
        )
        path = request.url.path
        request.state.ai_consent = None
        if identity[0] in {"api", "session"}:
            if path in {"/api/config", "/config"} and isinstance(
                request.state.storage.store, RuntimeStore
            ):
                request.state.ai_consent = await account_choice(request, identity[1])
            elif ai_consent.requires_check(request) and not await permitted(request, identity[1]):
                return JSONResponse({"detail": "외부 AI 전송 동의가 필요해요."}, status_code=428)
        # 첨부는 본문을 읽기 전에 알린 크기로 거절한다. 실제 크기는 라우터가 읽으면서 다시 확인한다.
        if request.method == "POST" and path in file_api.UPLOAD_PATHS:
            if refusal := file_api.refused_size(request):
                status, detail = refusal
                file_api.record_upload_refusal(request, status)
                return JSONResponse({"detail": detail}, status_code=status)
            return await call_next(request)
        mobile_body = request.method == "POST" and (
            path.endswith(("/mobile", "/steer", "/mobile-route", "/shopping-step"))
            or "x-mobile-token" in request.headers
        )
        inbox_body = request.method == "POST" and path.startswith("/api/runs/inbox/")
        if path == "/api/answer-reports" and request.method == "POST":
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or len(length) > 8 or int(length) > 104000:
                return JSONResponse({"detail": "신고 크기를 확인하세요."}, status_code=413)
        if mobile_body or inbox_body:
            size = request.headers.get("content-length", "")
            limit = (64 if inbox_body else 48) * 1024
            if not size.isdecimal() or len(size) > 8 or int(size) > limit:
                return JSONResponse({"detail": "요청 크기를 확인하세요."}, status_code=413)
        response = await call_next(request)
        # FastAPI의 기본 오류에는 거절한 화면과 입력값이 포함될 수 있다.
        if response.status_code == 422 and mobile_body:
            return JSONResponse({"detail": "모바일 요청 형식을 확인하세요."}, status_code=422)
        return response

    @app.middleware("http")
    async def check_access(request: Request, call_next):
        if cluster and not await cluster.available(request):
            return unavailable()
        is_dashboard = request.headers.get("host") == dashboard_access.HOST
        if is_dashboard:
            if not dashboard or not dashboard_access.permitted(request):
                return JSONResponse(
                    {"detail": "대시보드 경로가 아닙니다."},
                    404,
                    headers={"Cache-Control": "no-store"},
                )
            actor = await run_in_threadpool(dashboard.authenticate, request)
            if not actor:
                return JSONResponse(
                    {"detail": "Cloudflare Access 인증이 필요합니다."},
                    403,
                    headers={"Cache-Control": "no-store"},
                )
            request.state.can_view_dashboard = True
            request.state.inspector_configured = dashboard.inspect_owner is not None
            request.state.can_manage_keys = False
            request.state.can_view_metrics = True
            request.state.scope = scope_for("dashboard", actor)
            try:
                response = await call_next(request)
            except SQLAlchemyError:
                response = unavailable()
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
        elif os.path.normpath("/" + request.scope["path"].lstrip("/")).startswith("/dashboard"):
            return JSONResponse(
                {"detail": "전용 관리자 주소를 사용하세요."},
                403,
                headers={"Cache-Control": "no-store"},
            )
        elif (
            settings
            and settings.result_url
            and request.scope["path"] == RESULT_PATH
            and request.method == "POST"
        ):
            # 이 단일 경로만 KAT 전용 인증을 거치며 일반 세션을 생성하지 않는다.
            return await call_next(request)
        elif (
            app.state.gmail_mail
            and request.scope["path"] == gmail_mail.PUSH_PATH
            and request.method == "POST"
        ):
            # Google이 서명한 토큰을 경로 안에서 확인한다.
            return await call_next(request)
        elif shared and request.scope["path"] == "/health" and request.method == "GET":
            response = await call_next(request)
            if cluster:
                response.headers["X-Hearts-Runtime"] = cluster.version
            return response
        elif trusted is not None:
            try:
                response = await shared_request(request, call_next)
            except SQLAlchemyError:
                return unavailable()
        else:
            if not request.client or request.client.host not in {"127.0.0.1", "::1"}:
                return JSONResponse({"detail": "로컬 접속만 허용합니다."}, status_code=403)
            origin = request.headers.get("origin")
            if origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse(
                    {"detail": "같은 출처에서만 요청할 수 있습니다."}, status_code=403
                )
            response = await authenticated(request, call_next, ("local", "local"))
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    endpoints = APIRouter()

    async def config(request: Request):
        try:
            model_id = BedrockConfig.from_env(preset=bedrock_preset()).model_id
        except BedrockConfigError:
            model_id = None
        tools = [
            {
                "name": get_schedule.name,
                "description": schedule.DESCRIPTION if shared else get_schedule.description,
            }
        ]
        if search_provider.provider() is not None:
            tools.append({"name": "web_search", "description": web_search.DESCRIPTION})
        if kakao_local.enabled():
            tools.append({"name": "find_nearby_places", "description": nearby.DESCRIPTION})
            tools.append({"name": "show_on_map", "description": nearby.MAP_DESCRIPTION})
            tools.append({"name": "show_current_location", "description": nearby.HERE_DESCRIPTION})
        if transport.enabled():
            tools.append({"name": "browser_use", "description": WEB_DESCRIPTION})
        for tool in (ask_user, planner.plan_task):
            tools.append({"name": tool.name, "description": tool.description})
        service = (
            getattr(request.state, "booking", None) if request.url.path == "/api/config" else None
        )
        turns = request.state.storage.turns
        queue_available = bool(turns and turns.available)
        return {
            "inbox": inbox.config(request) if service else None,
            "booking": {
                "proposals": service is not None,
                "inquiry": bool(service and service.inquiry_ready),
                "demo_notices": bool(
                    service and booking.demo_round(request.state.scope) is not None
                ),
                "push_platforms": sorted(service.outbox.senders) if service else [],
            },
            "phone_enabled": settings is not None,
            "android_7b": request.state.android_7b or None,
            "match": first_match.SUPPORT if first_match.available(request) else None,
            "memory_enabled": conversation.enabled(),
            "memory": {"answers": conversation.enabled(), "proposals": conversation.enabled()},
            "runtime_7a": queue_available,
            "runtime_read_receipts": queue_available,
            "mock_phone": queue_available and request.state.scope.account_id is None,
            "kat_phone": queue_available
            and settings is not None
            and request.state.scope.account_id is None,
            "browser_sessions": queue_available
            and transport.enabled()
            and request.state.scope.account_id is None,
            "continues_runs": True,
            "location_requests": kakao_local.enabled(),
            "parcel_tracking": sweettracker.enabled(),
            "user_id": request.state.scope.user_id,
            "ai_consent": request.state.ai_consent,
            "shared": shared,
            "web_session": request.state.web_session,
            "developer_keys": request.state.can_manage_keys,
            "team_usage": request.state.can_view_team_usage,
            "read_tools": {
                "browser": transport.enabled() and request.state.scope.account_id is None,
                "calendar": isinstance(request.state.storage.store, RuntimeStore),
            },
            "default_mode": default_mode(),
            "openai_auto": automatic_routing(),
            "openai_model": openai_model_id() if os.getenv("OPENAI_API_KEY", "").strip() else None,
            "bedrock_model": model_id,
            "system_prompt": (ACTION_PROMPTS if settings else READ_PROMPTS).system
            + QUESTION_RULES
            + planner.RULES,
            "tools": tools,
            "mobile_use": MobileConfig(
                **mobile.SUPPORT.model_dump(),
                routing=True,
                vision=mobile.iphone_enabled()
                and ModelRoutes.load(default_mode()).uses_openai(ModelRole.MOBILE_PLAN),
            )
            if mobile.enabled(request)
            else None,
            "attachments": file_api.support(request),
            "browser": {
                "max_steps": MAX_BROWSER_STEPS,
                "max_model_calls": MAX_BROWSER_MODEL_CALLS,
                "timeout": BROWSER_TIMEOUT,
            }
            if transport.enabled()
            else None,
            "max_model_calls": MAX_MODEL_CALLS,
            "max_tool_calls": MAX_TOOL_CALLS,
        }

    # CI와 서버의 공개 명세는 KAT 키 설정 여부와 무관하게 같아야 한다.
    endpoints.include_router(phone.router)
    if engine is not None:
        # 고정 경로를 /runs/{run_id}보다 먼저 등록한다.
        endpoints.get(
            "/runs/usage", tags=["Agent Loop"], summary="내 API 키의 모델 사용량과 예상 비용"
        )(personal_usage)
    endpoints.include_router(memory_router)
    endpoints.include_router(proposal_router)
    endpoints.include_router(file_api.router)
    endpoints.include_router(parcels.router)
    endpoints.include_router(router)

    # 두 경로가 동일한 실행 개수 제한과 종료 처리를 공유한다.
    @asynccontextmanager
    async def playground_lifespan(app: FastAPI):
        try:
            async with AsyncExitStack() as stack:
                if cluster:
                    # 키 원장이 실제로 읽히는지 확인한 뒤에만 원 실행을 복원한다.
                    await run_in_threadpool(session_owner, engine, UUID(int=0))
                state = await stack.enter_async_context(lifespan(app))
                storage = state["storage"]
                proposals = MemoryProposals(
                    storage,
                    state["runs"],
                    phone=getattr(app.state, "phone", None) is not None,
                    booked=state["booking"].store.taken if state["booking"] else None,
                )
                proposals.start()
                if app.state.gmail_mail:
                    if mail_trial:
                        owner, mark = mail_trial
                        announce = None
                        if state["booking"]:
                            outbox = state["booking"].outbox
                            outbox.mail_notice = app.state.gmail_mail.notice
                            announce = outbox.announce
                        mail_runs = MailRuns(
                            storage, app.state.gmail_mail, scope_for("api", owner), mark, announce
                        )
                        stack.push_async_callback(mail_runs.close)
                    watching = asyncio.create_task(app.state.gmail_mail.keep_watching())
                    stack.callback(watching.cancel)
                # 저장소와 사용량 원장을 닫기 전에 진행 중인 확인을 멈춘다.
                stack.push_async_callback(proposals.close)
                state = {**state, "memory_proposals": proposals, "ws_commands": CommandBook()}
                state["operations"] = state["booking"].operations if state["booking"] else None
                if state["booking"] and not getattr(app.state, "journey_lab", None):
                    if binding := Partner.configured():
                        partner_http = await stack.enter_async_context(
                            httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False)
                        )
                        state["booking_partner"] = Partner(binding, partner_http)
                # 공용 앱에서 재시작하면 사라지는 할 일을 만들지 않는다.
                if (
                    engine is None
                    or widget_provider is not None
                    or not isinstance(storage.store, RuntimeStore)
                ):
                    yield state
                else:
                    async with httpx.AsyncClient(timeout=5, trust_env=False) as http:
                        lab = getattr(app.state, "journey_lab", None)
                        provider = IrisWidgets(
                            storage, state["runs"], http, extra_work=lab.widget if lab else None
                        )
                        app.state.widget_provider = provider
                        try:
                            yield state
                        finally:
                            app.state.widget_provider = None
                            await provider.close()
        finally:
            if app.state.gmail_mail:
                await run_in_threadpool(app.state.gmail_mail.close)
            if app.state.gmail is not None:
                await run_in_threadpool(app.state.gmail.close)
            if engine is not None:
                await run_in_threadpool(engine.dispose)

    routes = APIRouter(lifespan=playground_lifespan)
    routes.get("/config", response_model=WebConfig, tags=["설정"], summary="서버 설정 조회")(config)
    routes.post("/runs/read", status_code=202, include_in_schema=False)(start_read)
    routes.post("/runs/tools", status_code=202, include_in_schema=False)(start_tools)
    routes.post("/runs/gateway", status_code=202, include_in_schema=False)(start_gateway)
    routes.include_router(mock_phone.router)
    routes.include_router(kat_phone.router)
    routes.post("/runs/queue", status_code=202, include_in_schema=False)(start_queue)
    routes.post("/runs/queue/prepare", include_in_schema=False)(prepare_read)
    routes.post("/runs/queue/submit", status_code=202, include_in_schema=False)(submit_read)
    routes.get("/runs/{run_id}/timeline", include_in_schema=False)(timeline)

    @routes.websocket("/runs/ws")
    async def watch(socket: WebSocket):
        # HTTP 미들웨어는 소켓에 적용되지 않는다. 수락 전에 웹과 같은 신원을 확인한다.
        if cluster and not await cluster.available(socket):
            return await socket.close(code=1013)
        headers = socket.headers
        if (
            socket.scope.get("query_string")
            or socket.scope.get("subprotocols") != [PROTOCOL]
            or len(headers.getlist("origin")) != 1
            or len(headers.getlist("host")) != 1
            or any(key in headers for key in ("x-api-key", "authorization", "x-mobile-token"))
        ):
            return await socket.close(code=1008)

        key_id = None
        if trusted is None:
            scheme = "https" if socket.url.scheme == "wss" else "http"
            if (
                not socket.client
                or socket.client.host not in {"127.0.0.1", "::1"}
                or headers["origin"] != f"{scheme}://{headers['host']}"
            ):
                return await socket.close(code=1008)
            identity = ("local", "local")
        elif (
            len(headers.getlist("x-forwarded-proto")) != 1
            or len(headers.getlist("x-hearts-proxy-key")) != 1
            or not trusted(socket, False)
        ):
            return await socket.close(code=1008)
        elif user := headers.get("x-hearts-user"):
            if (
                headers.getlist("x-hearts-user") != [user]
                or not re.fullmatch(r"[a-zA-Z0-9._@+-]{1,128}", user)
                or "cookie" in headers
            ):
                return await socket.close(code=1008)
            identity = ("basic", user)
        else:
            key_id = sessions.key_id(socket)
            try:
                owner = await session_user(socket, key_id)
            except SQLAlchemyError:
                owner = None
            if not owner:
                return await socket.close(code=1008)
            identity = ("session", owner)

        scope = scope_for(*identity)
        if sockets[scope] >= 8 or sockets.total() >= 128:
            return await socket.close(code=1013)

        async def allowed():
            if cluster and not await cluster.available(socket):
                return False
            if key_id is None:
                return True
            with accounts.enter(identity[1], False):
                return await session_user(socket, key_id) == identity[1] and await permitted(
                    socket, identity[1]
                )

        def command_access():
            # HTTP와 같이 명령 처리와 계정 삭제가 겹치지 않게 한다. 구독 중에는 점유하지 않는다.
            return accounts.enter(identity[1], False) if key_id is not None else nullcontext()

        sockets[scope] += 1
        try:
            socket.state.scope = scope
            socket.state.usage_key_id = usage_id(key_id) if key_id else None
            await follow_run(socket, allowed, socket.state.ws_commands, command_access)
        finally:
            sockets[scope] -= 1
            if not sockets[scope]:
                del sockets[scope]

    routes.include_router(endpoints)
    if not shared:
        install_openai_key(routes)
    if engine is not None:
        api = APIRouter(
            prefix="/api",
            responses={
                401: {"description": "개인 API 키 누락, 오류, 만료 또는 폐기"},
                403: {"description": "프록시 또는 Origin 확인 실패"},
                503: {"description": "API 키 저장소 연결 실패"},
            },
        )
        api.include_router(account.router)
        api.include_router(ai_consent.router)
        api.include_router(answer_reports.router)
        api.include_router(mobile_router)
        api.get("/runs/{run_id}/timeline", include_in_schema=False)(android_timeline)

        @api.websocket("/runs/ws")
        async def watch_android(socket: WebSocket):
            # WebSocket은 HTTP 미들웨어를 거치지 않는다. 웹 세션·Basic과 섞지 않는다.
            if cluster and not await cluster.available(socket):
                return await socket.close(code=1013)
            headers = socket.headers
            if (
                not android_socket_user
                or trusted is None
                or socket.scope.get("query_string")
                or socket.scope.get("subprotocols") != [PROTOCOL]
                or any(
                    name in headers
                    for name in (
                        "origin",
                        "cookie",
                        "authorization",
                        "x-hearts-user",
                        "x-mobile-token",
                    )
                )
                or any(
                    len(headers.getlist(name)) != 1
                    for name in ("host", "x-forwarded-proto", "x-hearts-proxy-key")
                )
                or not trusted(socket, True)
            ):
                return await socket.close(code=1008)
            try:
                key = await run_in_threadpool(authenticate, engine, headers.getlist("x-api-key"))
            except SQLAlchemyError:
                key = None
            if key is None:
                return await socket.close(code=1008)
            scope = scope_for("api", key.owner)
            if not android_subscription(socket, scope):
                return await socket.close(code=1008)
            if sockets[scope] >= 8 or sockets.total() >= 128:
                return await socket.close(code=1013)

            async def allowed():
                if cluster and not await cluster.available(socket):
                    return False
                with accounts.enter(key.owner, False):
                    return await run_in_threadpool(session_owner, engine, key.id) == key.owner

            sockets[scope] += 1
            try:
                socket.state.scope = scope
                socket.state.usage_key_id = usage_id(key.id)
                await follow_run(socket, allowed, None, nullcontext)
            finally:
                sockets[scope] -= 1
                if not sockets[scope]:
                    del sockets[scope]

        api.get("/config", response_model=Config, tags=["설정"], summary="서버 설정 조회")(config)
        api.include_router(agenda.router)
        api.include_router(gmail_connection.router)
        app.state.widget_provider = widget_provider
        api.include_router(widget_router)
        api.include_router(inbox.router)
        api.include_router(gmail_mail.router)
        api.post("/runs/live-voice", tags=["음성 대화"])(first_match.portrait_voice)
        api.include_router(first_match.router)
        api.include_router(endpoints)
        if check_providers is not None:
            app.state.check_providers = check_providers
        else:
            app.state.open_booking = booking.running
            api.include_router(booking.router)
        api.include_router(check_router)
        routes.include_router(api)
        # 앱 시작 때 생성해 잘못된 명세는 배포 상태 검사 전에 실패시킨다.
        schema = developer_schema(api)

        @routes.api_route(SCHEMA_PATH, methods=["GET", "HEAD"], include_in_schema=False)
        async def openapi_document():
            return schema

    @routes.websocket("/{path:path}")
    async def unsupported_socket(socket: WebSocket):
        # 정적 파일 처리기는 HTTP만 받는다. 등록하지 않은 소켓 경로를 거절한다.
        await socket.close(code=1008)

    app.include_router(routes)
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


@cache
def __getattr__(name: str) -> FastAPI:
    """공용 서버는 install_playground만 가져온다. 로컬 진입점에서만 앱을 만든다."""
    if name != "app":
        raise AttributeError(name)
    app = FastAPI(title="Iris Agent Playground")
    install_playground(app, shared=False)
    return app
