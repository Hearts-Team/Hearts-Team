"""PC 한 대와 휴대폰 앱 하나만 쓰는 실제 주문 시험의 HTTP 경계."""

import base64
import re
import secrets
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.server_logging import protect_server_logs

from .session import Act, Conflict, Session, View, Voice

if TYPE_CHECKING:
    from .decision import Decisions
    from .google import GoogleSources
    from .naver import NaverOrders
    from .shopping import NaverShopping

HOST = "127.0.0.1"
PORT = 18082
ADDRESS = f"{HOST}:{PORT}"
MAX_BODY = 200_000

_PROBLEMS = {
    401: "PC에서 발급한 연결 코드를 확인해 주세요.",
    403: "이 PC의 앱 연결에서만 사용할 수 있어요.",
    404: "없는 주소예요.",
    405: "지원하지 않는 요청이에요.",
    409: "화면의 상태가 바뀌었어요. 현재 상태를 다시 확인해 주세요.",
    413: "보낸 내용이 너무 커요.",
    422: "요청 형식을 확인해 주세요.",
}


def _problem(status: int) -> JSONResponse:
    # 검증 오류의 기본 응답에는 사용자가 보낸 글이 들어간다.
    detail = _PROBLEMS.get(status, "요청을 처리하지 못했어요.")
    return JSONResponse({"detail": detail}, status_code=status)


async def _body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413)
    return bytes(body)


def create_app(
    *,
    token: str,
    orders: "NaverOrders | None",
    google: "GoogleSources | None",
    decisions: "Decisions | None",
    voice: Voice | None,
    shopping: "NaverShopping | None" = None,
) -> FastAPI:
    """None은 이번 실행에서 쓰지 않는 기능이다. 대신할 가상 결과는 만들지 않는다."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,}", token):
        raise ValueError("연결 코드는 영문과 숫자 24자 이상이어야 해요.")
    protect_server_logs()
    paired = token.encode()
    session = Session(
        orders=orders, google=google, decisions=decisions, voice=voice, shopping=shopping
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            await session.close()

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )

    @app.exception_handler(StarletteHTTPException)
    async def refused(request: Request, exc: StarletteHTTPException):
        return _problem(exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        return _problem(422)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, exc: Conflict):
        return _problem(409)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        headers = request.headers
        codes = [code.encode("latin-1") for code in headers.getlist("x-hearts-pair")]
        if headers.getlist("host") != [ADDRESS] or any(
            origin != f"http://{ADDRESS}" for origin in headers.getlist("origin")
        ):
            # 브라우저에서 연 다른 사이트가 이 주소로 보내는 요청도 막는다.
            response = _problem(403)
        elif request.url.path == "/cart-ready":
            # The Aside process may only check whether this specific add is still in flight.
            # It receives neither the phone's pairing code nor any part of the conversation.
            permits = headers.getlist("x-hearts-cart")
            allowed = (
                request.method == "GET"
                and shopping is not None
                and len(permits) == 1
                and session.view().pending
                and shopping.take_permit(permits[0])
            )
            response = Response(status_code=204 if allowed else 403)
        elif len(codes) != 1 or not secrets.compare_digest(codes[0], paired):
            response = _problem(401)
        else:
            session.begin()
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/state")
    async def state() -> View:
        return session.view()

    @app.post("/act")
    async def act(request: Request) -> View:
        body = await _body(request)
        try:
            action = Act.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422) from None
        return session.act(action, body)

    @app.get("/audio")
    async def audio(after: Annotated[int, Query(ge=0, le=2**31 - 1)]):
        return {
            "chunks": [
                {"seq": seq, "speaker": speaker, "pcm": base64.b64encode(pcm).decode("ascii")}
                for seq, speaker, pcm in session.audio(after)
            ]
        }

    return app
