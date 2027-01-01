"""휴대폰에 공개할 nginx 경로와 신뢰 헤더만 실제 공용 앱에 전달한다."""

import re
from collections.abc import Callable
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

HOST = "192.0.2.10"
NGINX = Path(__file__).resolve().parents[2] / "deploy/playground.nginx.conf.example"
CLIENT_HEADERS = {
    b"accept",
    b"content-length",
    b"content-type",
    b"last-event-id",
    b"origin",
    # 서버가 Android 앱인지 구분할 때 쓴다. nginx도 그대로 넘긴다.
    b"user-agent",
    b"x-api-key",
    b"x-calendar-access-token",
    b"x-file-id",
    b"x-file-name",
    b"x-hearts-booking-view",
    b"x-hearts-platform",
    b"x-hearts-request-id",
    b"x-mobile-token",
}


def _locations() -> tuple[re.Pattern, set[str]]:
    # 웹 세션, 관리자 인증, KAT 콜백은 휴대폰의 진입점이 아니다.
    config = NGINX.read_text(encoding="utf-8")
    patterns = re.findall(r'^\s*location ~ "(\^/api/[^"\n]+)" \{', config, re.MULTILINE)
    exact = set(re.findall(r"^\s*location = (/api/\S+|/health) \{", config, re.MULTILINE))
    if len(patterns) != 1 or "/api/auth/google" not in exact:
        raise RuntimeError("nginx 예시에서 휴대폰 API 경로를 확인할 수 없어요.")
    return re.compile(patterns[0]), exact


class PhoneProxy:
    def __init__(self, app: ASGIApp, secret: str, google: Callable[[], str], calendar: str):
        self.app = app
        self.api, self.exact = _locations()
        self.trusted = [
            (b"host", HOST.encode()),
            (b"x-forwarded-proto", b"https"),
            (b"x-forwarded-for", b"127.0.0.1"),
            (b"x-hearts-proxy-key", secret.encode()),
        ]
        self.google = google
        self.calendar = calendar

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope["path"], scope["method"]
        if method == "GET" and path in ("/__qa/google-token", "/__qa/calendar-token"):
            headers = Headers(scope=scope)
            # 외부 사이트가 브라우저의 DNS 재바인딩으로 시험용 토큰을 읽지 못하게 한다.
            if not headers.getlist("origin") and re.fullmatch(
                r"(?:127\.0\.0\.1|localhost)(?::\d+)?", headers.get("host", "")
            ):
                body = (
                    {"id_token": self.google()}
                    if path == "/__qa/google-token"
                    else {"access_token": self.calendar}
                )
                response = JSONResponse(body, headers={"Cache-Control": "no-store"})
                return await response(scope, receive, send)
        if (
            method not in {"GET", "POST", "PUT", "DELETE"}
            or (path not in self.exact and not self.api.fullmatch(path))
            or (path.startswith("/api/auth/") and method != "POST")
            or (path == "/health" and method != "GET")
        ):
            return await Response(status_code=404)(scope, receive, send)
        forwarded = [
            (name.lower(), value)
            for name, value in scope["headers"]
            if name.lower() in CLIENT_HEADERS
            # 로그인 전의 경로에는 nginx처럼 키를 넘기지 않는다.
            and not (path.startswith(("/api/auth/", "/health")) and name.lower() == b"x-api-key")
        ]
        # ASGI의 send와 receive를 그대로 넘겨 SSE 청크와 연결 해제를 지연시키지 않는다.
        trusted = scope | {"headers": forwarded + self.trusted, "scheme": "https"}
        await self.app(trusted, receive, send)
