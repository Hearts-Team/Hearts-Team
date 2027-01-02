"""단일 프로세스 Playground용 세션. 원문 키 대신 DB의 키 식별자만 연결한다."""

import secrets
from collections import OrderedDict
from time import monotonic
from uuid import UUID

from fastapi import Request, Response
from starlette.requests import HTTPConnection

COOKIE = "__Host-hearts-session"
SESSION_SECONDS = 8 * 60 * 60
MAX_SESSIONS = 512


class PlaygroundSessions:
    def __init__(self):
        self._sessions: OrderedDict[str, tuple[UUID, float]] = OrderedDict()

    def login(self, request: Request, key_id: UUID) -> Response:
        self._sessions.pop(request.cookies.get(COOKIE, ""), None)
        if len(self._sessions) >= MAX_SESSIONS:
            self._sessions.popitem(last=False)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = (key_id, monotonic() + SESSION_SECONDS)
        response = Response(status_code=204)
        response.set_cookie(
            COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict"
        )
        return response

    def key_id(self, request: HTTPConnection) -> UUID | None:
        token = request.cookies.get(COOKIE, "")
        session = self._sessions.get(token)
        if session is None:
            return None
        key_id, deadline = session
        if monotonic() >= deadline:
            del self._sessions[token]
            return None
        return key_id

    def logout(self, request: Request) -> Response:
        self._sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
        return response
