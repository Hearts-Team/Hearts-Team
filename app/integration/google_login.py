"""앱의 Google ID 토큰으로 개인 API 키를 발급한다.

기존 팀원은 이메일에 연결된 소유자를 유지한다. 공개 가입을 켠 서버에서는
그 밖의 계정에 Google 계정별로 고유한 소유자를 부여한다.
"""

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import jwt
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from app.core.developer_keys import IssuedKey, issue
from app.integration.login_email import remember_email, verified_email

PATH = "/api/auth/google"
CERTS = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

# 관리자 발급 이름에 쓸 수 없는 구분자로 기존 소유자와 분리한다.
PUBLIC_PREFIX = "google:"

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
    signup: bool = False

    def __repr__(self) -> str:
        return f"GoogleLogin(clients={len(self.client_ids)}, allowed={len(self.allow)})"

    @classmethod
    def from_env(cls) -> "GoogleLogin | None":
        ids = frozenset(
            v.strip() for v in os.getenv("HEARTS_GOOGLE_CLIENT_IDS", "").split(",") if v.strip()
        )
        mode = os.getenv("HEARTS_GOOGLE_SIGNUP", "0").strip()
        if mode not in {"0", "1"}:
            raise RuntimeError("HEARTS_GOOGLE_SIGNUP은 0 또는 1이어야 합니다.")
        signup = mode == "1"
        allow = {}
        for item in os.getenv("HEARTS_GOOGLE_LOGIN_ALLOW", "").split(","):
            if not item.strip():
                continue
            email, _, owner = item.partition("=")
            if not email.strip() or not owner.strip():
                raise RuntimeError("HEARTS_GOOGLE_LOGIN_ALLOW는 `이메일=소유자` 목록이어야 합니다.")
            if owner.strip().startswith(PUBLIC_PREFIX):
                raise RuntimeError("공개 가입용 소유자 이름은 팀원에게 지정할 수 없습니다.")
            allow[email.strip().lower()] = owner.strip()
        if not ids and not allow and not signup:
            return None
        if not ids or not (allow or signup):
            raise RuntimeError(
                "Google 로그인에는 클라이언트 ID와 허용 목록 또는 공개 가입 설정이 필요합니다."
            )
        return cls(ids, allow, signup)

    def owner(self, id_token: str, signing_key: SigningKey) -> str:
        return self.identity(id_token, signing_key)[0]

    def identity(self, id_token: str, signing_key: SigningKey) -> tuple[str, str | None]:
        """ID 토큰을 확인하고 허용된 키 소유자와 확인된 이메일을 돌려준다."""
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
        subject = claims["sub"]
        if claims.get("iss") not in ISSUERS or not isinstance(subject, str) or not subject.strip():
            raise LoginRejected("invalid")
        email = claims.get("email")
        if (
            not isinstance(email, str)
            or not email.strip()
            or claims.get("email_verified") not in (True, "true")
        ):
            raise LoginRejected("not_allowed")
        if owner := self.allow.get(email.lower()):
            return owner, verified_email(claims)
        if not self.signup:
            raise LoginRejected("not_allowed")
        # 같은 계정은 이메일이나 로그인 기기가 바뀌어도 하나의 소유자로 연결한다.
        return PUBLIC_PREFIX + hashlib.sha256(subject.encode()).hexdigest(), verified_email(claims)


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
            403: {"description": "확인된 이메일이 없거나 가입할 수 없는 계정입니다."},
        },
    )
    async def google(request: Request, body: GoogleLoginRequest) -> IssuedKey:
        try:
            owner, email = await run_in_threadpool(login.identity, body.id_token, signing_key)
        except LoginRejected as rejected:
            if rejected.code == "not_allowed":
                raise HTTPException(403, "이 계정으로 로그인할 수 없습니다.") from None
            raise HTTPException(401, "Google 로그인을 확인하지 못했습니다.") from None
        except jwt.PyJWKClientError:
            raise HTTPException(401, "Google 로그인을 확인하지 못했습니다.") from None
        issued = await run_in_threadpool(issue, engine, owner, replace_oldest=True)
        await remember_email(getattr(request.state, "storage", None), engine, issued, email)
        return issued

    return router
