"""Apple과 카카오의 서명된 ID 토큰으로 개인 키를 발급한다."""

import hashlib
import os
import secrets
import time
from dataclasses import dataclass

import jwt
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from app.core.developer_keys import IssuedKey, issue
from app.integration.login_email import remember_email, verified_email


@dataclass(frozen=True)
class Provider:
    name: str
    issuer: str
    certificates: str


APPLE = Provider("apple", "https://appleid.apple.com", "https://appleid.apple.com/auth/keys")
KAKAO = Provider(
    "kakao", "https://kauth.kakao.com", "https://kauth.kakao.com/.well-known/jwks.json"
)
PROVIDERS = (APPLE, KAKAO)
PUBLIC_PREFIXES = tuple(f"{provider.name}:" for provider in PROVIDERS)


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_token: str = Field(min_length=1, max_length=8192, repr=False)


def signing_key(provider: Provider):
    client = jwt.PyJWKClient(provider.certificates, lifespan=3600, timeout=8)
    return lambda token: client.get_signing_key_from_jwt(token).key


def login_router(provider: Provider, audience: str, engine: sa.Engine) -> APIRouter:
    prefix = f"/api/auth/{provider.name}"
    router = APIRouter(prefix=prefix, tags=["로그인"])
    key = signing_key(provider)
    audiences = {part.strip() for part in audience.split(",") if part.strip()}
    # 한 프로세스의 이벤트 루프에서만 읽고 쓴다. 재시작하면 다시 로그인을 시작한다.
    pending: dict[str, float] = {}

    @router.post("/nonce", summary=f"{provider.name} 로그인 시작")
    async def challenge() -> dict[str, str]:
        now = time.monotonic()
        while pending and next(iter(pending.values())) <= now:
            del pending[next(iter(pending))]
        if len(pending) >= 4096:
            raise HTTPException(429, "잠시 후 다시 시도해 주세요.")
        nonce = secrets.token_urlsafe(32)
        pending[nonce] = now + 300
        return {"nonce": nonce}

    def verify(token: str) -> dict:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise jwt.InvalidTokenError()
        # 여러 앱 ID를 등록하더라도 토큰 자체에는 한 개의 aud만 허용한다.
        claims = jwt.decode(
            token,
            key(token),
            algorithms=["RS256"],
            audience=list(audiences),
            issuer=provider.issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
        )
        if not isinstance(claims["aud"], str) or claims["aud"] not in audiences:
            raise jwt.InvalidTokenError()
        return claims

    @router.post("", summary=f"{provider.name} 계정으로 개인 API 키 받기")
    async def login(request: Request, body: Credential) -> IssuedKey:
        invalid = HTTPException(401, "로그인을 확인하지 못했습니다.")
        try:
            claims = await run_in_threadpool(verify, body.id_token)
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            raise invalid from None
        subject, nonce = claims["sub"], claims["nonce"]
        if not isinstance(subject, str) or not subject.strip() or not isinstance(nonce, str):
            raise invalid
        # 서명 확인이 끝나면 다음 await 전에 원자적으로 소비한다.
        if pending.pop(nonce, 0) <= time.monotonic():
            raise invalid
        digest = hashlib.sha256(subject.encode()).hexdigest()
        issued = await run_in_threadpool(
            issue, engine, f"{provider.name}:{digest}", replace_oldest=True
        )
        await remember_email(
            getattr(request.state, "storage", None), engine, issued, verified_email(claims)
        )
        return issued

    return router


def configured(engine: sa.Engine) -> list[APIRouter]:
    routers = []
    for provider in PROVIDERS:
        audience = os.getenv(f"HEARTS_{provider.name.upper()}_CLIENT_ID", "").strip()
        if audience:
            routers.append(login_router(provider, audience, engine))
    return routers
