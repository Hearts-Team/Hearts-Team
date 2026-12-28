"""앱의 "Google로 로그인". Google ID 토큰을 확인해 허용 목록의 팀원에게 개인 API 키를 발급한다.

    앱 → Google 로그인 → ID 토큰
       → POST /api/auth/google {"id_token": ...}
       → 서명·발급자·만료·대상 앱(aud)·이메일 확인 → 허용 목록 → 기존 개인 API 키 발급

- 설정이 없으면 경로를 열지 않는다.
  - HEARTS_GOOGLE_CLIENT_IDS: 우리 앱의 OAuth 클라이언트 ID 목록(쉼표 구분)
  - HEARTS_GOOGLE_LOGIN_ALLOW: `이메일=키 소유자 이름` 목록(쉼표 구분)
- 키 소유자 이름은 관리자가 발급하던 이름과 같게 둔다. 그래야 같은 실행 기록과 통화를 본다.
- ID 토큰과 이메일은 저장하거나 로그에 남기지 않는다. 키 DB에는 기존처럼 소유자 이름만 남는다.
- 활성 키가 한도면 그 소유자의 가장 오래된 키를 폐기하고 새로 발급한다.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import jwt
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from app.core.developer_keys import IssuedKey, issue

PATH = "/api/auth/google"
CERTS = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

SigningKey = Callable[[str], object]


class LoginRejected(Exception):
    """사유 코드만 담는다: invalid, not_allowed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GoogleLogin:
    client_ids: frozenset[str]
    allow: Mapping[str, str]

    def __repr__(self) -> str:
        return f"GoogleLogin(clients={len(self.client_ids)}, allowed={len(self.allow)})"

    @classmethod
    def from_env(cls) -> "GoogleLogin | None":
        ids = frozenset(
            v.strip() for v in os.getenv("HEARTS_GOOGLE_CLIENT_IDS", "").split(",") if v.strip()
        )
        allow = {}
        for item in os.getenv("HEARTS_GOOGLE_LOGIN_ALLOW", "").split(","):
            if not item.strip():
                continue
            email, _, owner = item.partition("=")
            if not email.strip() or not owner.strip():
                raise RuntimeError("HEARTS_GOOGLE_LOGIN_ALLOW는 `이메일=소유자` 목록이어야 합니다.")
            allow[email.strip().lower()] = owner.strip()
        if not ids and not allow:
            return None
        if not ids or not allow:
            raise RuntimeError("Google 로그인에는 클라이언트 ID와 허용 목록이 모두 필요합니다.")
        return cls(ids, allow)

    def owner(self, id_token: str, signing_key: SigningKey) -> str:
        """ID 토큰을 확인하고 허용된 키 소유자 이름을 돌려준다."""
        try:
            claims = jwt.decode(
                id_token,
                signing_key(id_token),
                algorithms=["RS256"],
                audience=sorted(self.client_ids),
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
        except jwt.PyJWTError:
            raise LoginRejected("invalid") from None
        if claims.get("iss") not in ISSUERS:
            raise LoginRejected("invalid")
        # 확인된 이메일만 허용 목록과 비교한다.
        if claims.get("email_verified") not in (True, "true"):
            raise LoginRejected("not_allowed")
        owner = self.allow.get(str(claims.get("email", "")).lower())
        if owner is None:
            raise LoginRejected("not_allowed")
        return owner


def google_signing_key() -> SigningKey:
    """Google 공개 키로 서명을 확인한다. 키 목록은 PyJWKClient가 캐시한다."""
    client = jwt.PyJWKClient(CERTS, cache_keys=True, lifespan=3600, timeout=10)
    return lambda token: client.get_signing_key_from_jwt(token).key


class GoogleLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_token: str = Field(min_length=1, max_length=4096, repr=False)


def login_router(login: GoogleLogin, engine: sa.Engine, signing_key: SigningKey) -> APIRouter:
    router = APIRouter(tags=["로그인"])

    @router.post(
        PATH,
        summary="Google 계정으로 로그인하고 개인 API 키 받기",
        responses={
            401: {"description": "Google 로그인을 확인하지 못했습니다."},
            403: {"description": "허용 목록에 없는 계정입니다."},
        },
    )
    async def google(body: GoogleLoginRequest) -> IssuedKey:
        try:
            owner = await run_in_threadpool(login.owner, body.id_token, signing_key)
        except LoginRejected as rejected:
            if rejected.code == "not_allowed":
                raise HTTPException(403, "허용 목록에 없는 계정입니다.") from None
            raise HTTPException(401, "Google 로그인을 확인하지 못했습니다.") from None
        except jwt.PyJWKClientError:
            raise HTTPException(401, "Google 로그인을 확인하지 못했습니다.") from None
        return await run_in_threadpool(issue, engine, owner, replace_oldest=True)

    return router
