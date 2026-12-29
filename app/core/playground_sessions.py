"""단일 프로세스 Playground용 세션. 원문 키 대신 DB의 키 식별자만 연결한다."""

import secrets
from collections import OrderedDict
from time import monotonic
from uuid import UUID, uuid4

from fastapi import Request, Response

from app.contracts import Scope
from app.core.run_access import RunAccess

COOKIE = "__Host-hearts-session"
SESSION_SECONDS = 8 * 60 * 60
MAX_SESSIONS = 512


class PlaygroundSessions:
    def __init__(self):
        self._sessions: OrderedDict[str, tuple[RunAccess, float]] = OrderedDict()

    def login(self, request: Request, key_id: UUID, scope: Scope) -> Response:
        self._sessions.pop(request.cookies.get(COOKIE, ""), None)
        if len(self._sessions) >= MAX_SESSIONS:
            self._sessions.popitem(last=False)
        token = secrets.token_urlsafe(32)
        # 실행 기록에는 쿠키와 무관한 세션 식별자만 남긴다.
        access = RunAccess(key_id=key_id, scope=scope, session_id=uuid4())
        self._sessions[token] = (access, monotonic() + SESSION_SECONDS)
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict"
        )
        return response

    def access(self, request: Request) -> RunAccess | None:
        token = request.cookies.get(COOKIE, "")
        session = self._sessions.get(token)
        if session is None:
            return None
        access, deadline = session
        if monotonic() >= deadline:
            del self._sessions[token]
            return None
        return access

    def active(self, access: RunAccess) -> bool:
        now = monotonic()
        return any(
            value == access and now < deadline for value, deadline in self._sessions.values()
        )

    def logout(self, request: Request) -> Response:
        self._sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
        return response
