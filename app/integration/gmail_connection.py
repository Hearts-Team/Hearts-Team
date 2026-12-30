"""앱에서 Gmail을 연결하고, 상태를 확인하고, 끊는다.

    앱에서 Google 동의 → 한 번만 쓰는 인증 코드
      → PUT /api/connections/gmail → 서버가 코드를 갱신 토큰으로 교환 → 암호화해 저장

동의 화면은 앱이 띄우므로 서버에는 Google이 돌아올 주소(도메인)가 필요 없다.
설정이 없으면 상태는 unavailable이고 연결 요청은 503이다. 네 값을 모두 넣어야 켜진다.
"""

import hashlib
import os
import time
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.contracts import Scope
from app.core.database import booking_database

from .connections import (
    GMAIL,
    ConnectionStore,
    TokenCipher,
    TokenUnavailable,
    TokenUnreadable,
    kms_client,
)
from .oauth import EXPIRY_MARGIN, GMAIL_METADATA, Client, GrantRejected, OAuthError, _exchange

PATH = "/api/connections/gmail"
GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
SETTINGS = (
    "HEARTS_GMAIL_KMS_KEY",
    "HEARTS_GMAIL_WEB_CLIENT_ID",
    "HEARTS_GMAIL_WEB_CLIENT_SECRET",
    "HEARTS_GMAIL_IOS_CLIENT_ID",
)


class ReconnectRequired(Exception):
    """저장된 권한으로는 더 읽을 수 없다. 사용자가 다시 연결해야 한다."""


class ScopeMissing(Exception):
    """사용자가 동의 화면에서 메일 권한을 허락하지 않았다."""


def _client(client_id: str, secret: str = "") -> Client:
    return Client(client_id, secret, auth_uri="", token_uri=TOKEN_URI)


class GmailConnections:
    def __init__(
        self,
        store: ConnectionStore,
        web: Client,
        ios: Client,
        http: httpx.Client,
        now: Callable[[], float] = time.monotonic,
        dispose: Callable[[], None] = lambda: None,
    ):
        self.store = store
        self._web = web
        self._ios = ios
        self._http = http
        self._now = now
        # 메일 주소를 저장하지 않고 알아보는 데 쓴다. 비밀값이 바뀌면 다음 신호 신청 때 다시 계산한다.
        self.hash_key = hashlib.sha256(
            b"hearts:gmail-account:" + web.client_secret.encode()
        ).digest()
        self._dispose = dispose
        # 접근 토큰은 메모리에만 둔다. 암호문이 바뀌면 쓰지 않으므로 끊거나 다시 연결하면 바로 무효다.
        # 토큰이 None이면 Google이 거절한 연결이다. 다시 묻지 않아 KMS와 Google 호출이 늘지 않는다.
        self._access: dict[tuple[UUID, UUID], tuple[bytes, str | None, float]] = {}

    def close(self) -> None:
        self._http.close()
        self._dispose()

    def connect(self, scope: Scope, code: str, verifier: str | None) -> None:
        """인증 코드를 갱신 토큰으로 바꿔 저장한다. verifier는 iOS 앱만 보낸다."""
        client, data = self._web, {"redirect_uri": ""}
        if verifier is not None:
            # iOS 앱은 자기 클라이언트 ID를 뒤집은 주소로 코드를 받는다.
            client = self._ios
            scheme = ".".join(reversed(client.client_id.split(".")))
            data = {"redirect_uri": f"{scheme}:/oauth2redirect", "code_verifier": verifier}
        token = _exchange(
            client, {"grant_type": "authorization_code", "code": code} | data, self._http
        )
        if {GMAIL_METADATA, GMAIL_READONLY}.isdisjoint(token.get("scope", "").split()):
            raise ScopeMissing
        if not token.get("refresh_token"):
            raise GrantRejected("갱신 토큰을 받지 못했습니다.")
        self.store.save(scope, GMAIL, client.client_id, token["refresh_token"])

    def access_token(self, scope: Scope) -> str | None:
        """메일을 읽을 짧은 토큰. 연결하지 않았으면 None을 돌려준다."""
        connection = self.store.load(scope, GMAIL)
        owner = (scope.user_id, scope.assistant_id)
        if connection is None:
            self._access.pop(owner, None)
            return None
        encrypted, token, expires_at = self._access.get(owner, (b"", None, 0.0))
        if encrypted != connection.encrypted_token or self._now() >= expires_at:
            token, expires_at = self._refresh(scope, connection)
            self._access[owner] = (connection.encrypted_token, token, expires_at)
        if token is None:
            raise ReconnectRequired
        return token

    def _refresh(self, scope: Scope, connection) -> tuple[str | None, float]:
        clients = {client.client_id: client for client in (self._web, self._ios)}
        client = clients.get(connection.client_id)
        if client is None:
            return None, float("inf")
        try:
            refresh_token = self.store.refresh_token(scope, GMAIL, connection)
            reply = _exchange(
                client, {"grant_type": "refresh_token", "refresh_token": refresh_token}, self._http
            )
        except (TokenUnreadable, GrantRejected):
            return None, float("inf")
        return reply["access_token"], self._now() + int(reply["expires_in"]) - EXPIRY_MARGIN

    def disconnect(self, scope: Scope) -> bool:
        """우리 쪽 토큰을 먼저 지우고 Google에도 철회를 요청한다. 철회까지 확인했으면 True."""
        connection = self.store.load(scope, GMAIL)
        if connection is None:
            return True
        try:
            refresh_token = self.store.refresh_token(scope, GMAIL, connection)
        except (TokenUnavailable, TokenUnreadable):
            refresh_token = None
        self.store.delete(scope, GMAIL)
        self._access.pop((scope.user_id, scope.assistant_id), None)
        if refresh_token is None:
            return False
        try:
            reply = self._http.post(REVOKE_URI, data={"token": refresh_token})
        except httpx.HTTPError:
            return False
        # 이미 만료됐거나 사용자가 먼저 철회한 토큰이면 Google은 400을 준다.
        return reply.status_code in (200, 400)


def from_env() -> GmailConnections | None:
    values = [os.getenv(name, "").strip() for name in SETTINGS]
    if not any(values):
        return None
    if not all(values):
        raise RuntimeError("Gmail 연결에는 " + ", ".join(SETTINGS) + "가 모두 필요합니다.")
    key, web, secret, ios = values
    engine = booking_database()
    return GmailConnections(
        ConnectionStore(engine, TokenCipher(kms_client(), key)),
        _client(web, secret),
        _client(ios),
        httpx.Client(timeout=10, trust_env=False),
        dispose=engine.dispose,
    )


class GmailConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(
        min_length=1, max_length=512, repr=False, description="Google이 앱에 준 1회용 인증 코드"
    )
    code_verifier: str | None = Field(
        default=None,
        min_length=43,
        max_length=128,
        repr=False,
        description="iOS 앱이 동의를 요청할 때 만든 PKCE 값. Android 앱은 보내지 않습니다.",
    )


class GmailStatus(BaseModel):
    status: Literal["unavailable", "not_connected", "connected", "reconnect_required"] = Field(
        description="unavailable이면 이 서버에서 Gmail 연결을 쓰지 않습니다. "
        "reconnect_required이면 메일을 읽을 수 없으니 다시 연결하도록 안내합니다."
    )


class GmailDisconnected(BaseModel):
    status: Literal["not_connected"] = "not_connected"
    google_access_revoked: bool = Field(
        description="거짓이면 서버의 토큰은 지웠지만 Google의 권한 철회를 확인하지 못했습니다. "
        "Google 계정의 연결된 앱에서 직접 지우도록 안내합니다."
    )


router = APIRouter(
    prefix="/connections/gmail",
    tags=["외부 계정 연결"],
    responses={503: {"description": "Gmail 연결을 설정하지 않았거나 지금 확인할 수 없습니다."}},
)


def _service(request: Request) -> GmailConnections:
    service = request.app.state.gmail
    if service is None:
        raise HTTPException(503, "이 서버에서는 Gmail을 연결할 수 없습니다.")
    return service


Service = Annotated[GmailConnections, Depends(_service)]
UNAVAILABLE = "지금은 Gmail 연결을 확인할 수 없습니다. 잠시 후 다시 시도하세요."


def _unavailable():
    return HTTPException(503, UNAVAILABLE)


@router.get("", summary="Gmail 연결 상태 확인")
def status(request: Request) -> GmailStatus:
    service = request.app.state.gmail
    if service is None:
        return GmailStatus(status="unavailable")
    try:
        token = service.access_token(request.state.scope)
    except ReconnectRequired:
        return GmailStatus(status="reconnect_required")
    except (OAuthError, TokenUnavailable, sa.exc.SQLAlchemyError):
        raise _unavailable() from None
    return GmailStatus(status="connected" if token else "not_connected")


@router.put(
    "",
    summary="Gmail 연결하기. 이미 연결했으면 새 권한으로 교체",
    responses={
        400: {"description": "인증 코드가 만료됐거나 이미 사용됐습니다. 다시 동의받으세요."},
        403: {"description": "사용자가 메일 권한을 허락하지 않았습니다."},
    },
)
def connect(
    body: GmailConnectRequest, request: Request, service: Service, after: BackgroundTasks
) -> GmailStatus:
    try:
        service.connect(request.state.scope, body.code, body.code_verifier)
    except ScopeMissing:
        raise HTTPException(403, "메일 권한이 없습니다. 동의 화면에서 허락해 주세요.") from None
    except GrantRejected:
        raise HTTPException(400, "Google 동의가 만료되었습니다. 다시 연결해 주세요.") from None
    except (OAuthError, TokenUnavailable, sa.exc.SQLAlchemyError):
        raise _unavailable() from None
    if mail := request.app.state.gmail_mail:
        mail.forget(request.state.scope)
        after.add_task(mail.start, request.state.scope)
    return GmailStatus(status="connected")


@router.delete("", summary="Gmail 연결 끊기")
def disconnect(request: Request, service: Service) -> GmailDisconnected:
    mail = request.app.state.gmail_mail
    if mail:
        mail.stop(request.state.scope)
    try:
        revoked = service.disconnect(request.state.scope)
    except sa.exc.SQLAlchemyError:
        raise _unavailable() from None
    if mail:
        mail.forget(request.state.scope)
    return GmailDisconnected(google_access_revoked=revoked)
