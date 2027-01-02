"""Only verified Cloudflare Access application sessions can enter the Iris dashboard."""

import os
import re
import secrets

import jwt
from fastapi import Request

HOST = "admin.heyiris.xyz"
ORIGIN = f"https://{HOST}"
_ASSET = re.compile(
    r"/dashboard/(?:index\.html|dashboard\.css|"
    r"(?:dashboard|analysis|shared|trace|cloud|operations|accounts)\.js)?"
)
_ID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_READ = re.compile(
    rf"/(?:runs/(?:dashboard(?:/aws|/usage|/accounts)?|metrics|records/{_ID})|developer/answer-reports)"
)
_WRITE = re.compile(rf"/runs/records/(?:search|{_ID}/(?:note|review))")


def permitted(request: Request) -> bool:
    """Nginx already removed /admin. Even a valid Access session is not a key administrator."""
    path = request.scope["path"]
    if path == "/runs/dashboard/inspect":
        return request.method in ("GET", "HEAD", "POST")
    if request.method in ("GET", "HEAD"):
        return bool(_ASSET.fullmatch(path) or _READ.fullmatch(path))
    return bool(request.method == "POST" and _WRITE.fullmatch(path))


class DashboardAccess:
    def __init__(self) -> None:
        team = os.getenv("HEARTS_DASHBOARD_TEAM", "").strip().lower()
        self.audience = os.getenv("HEARTS_DASHBOARD_AUD", "").strip()
        self.proxy = os.getenv("PLAYGROUND_PROXY_KEY", "")
        self.emails = {
            entry.strip().lower()
            for entry in os.getenv("HEARTS_DASHBOARD_EMAILS", "").split(",")
            if re.fullmatch(r"[^@\s*,]+@[^@\s*,]+\.[^@\s*,]+", entry.strip())
        }
        owner = os.getenv("HEARTS_DASHBOARD_INSPECT_OWNER", "").strip().lower()
        self.inspect_owner = owner if owner in self.emails else None
        self.keys = None
        if (
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", team)
            and self.audience
            and self.emails
        ):
            self.issuer = f"https://{team}.cloudflareaccess.com"
            self.keys = jwt.PyJWKClient(
                self.issuer + "/cdn-cgi/access/certs", lifespan=300, timeout=4
            )

    def authenticate(self, request: Request) -> str | None:
        h = request.headers
        origins = h.getlist("origin")
        if origins and origins != [ORIGIN]:
            return None
        if request.method == "POST" and (
            not origins
            or h.get("content-type", "").split(";")[0].strip().lower() != "application/json"
        ):
            return None
        headers = h.getlist("cf-access-jwt-assertion")
        proxy_keys = h.getlist("x-hearts-proxy-key")
        if (
            h.getlist("host") != [HOST]
            or h.getlist("x-forwarded-proto") != ["https"]
            or any(name in h for name in ("authorization", "x-hearts-user", "x-api-key"))
            or not self.proxy
            or len(proxy_keys) != 1
            or not secrets.compare_digest(proxy_keys[0].encode(), self.proxy.encode())
            or len(headers) != 1
            or not 0 < len(headers[0]) <= 16384
        ):
            return None
        return self.verify(headers[0], request=request)

    def verify(self, token: str, *, request: Request | None = None) -> str | None:
        if self.keys is None:
            return None
        try:
            header = jwt.get_unverified_header(token)
            if (
                header.get("alg") != "RS256"
                or not isinstance(header.get("kid"), str)
                or not header["kid"]
            ):
                return None
            claims = jwt.decode(
                token,
                self.keys.get_signing_key_from_jwt(token).key,
                algorithms=["RS256"],
                issuer=self.issuer,
                audience=self.audience,
                options={"require": ["exp", "iat", "iss", "sub", "aud", "email"]},
            )
            email, subject = claims["email"], claims["sub"]
            if (
                claims.get("type") == "app"
                and isinstance(email, str)
                and email.lower() in self.emails
                and isinstance(subject, str)
                and subject.strip()
            ):
                # 요청 헤더의 이메일은 사용하지 않는다. 검증한 JWT의 주소도 요청에 남기지 않는다.
                if request is not None:
                    request.state.can_manage_inspector = self.inspect_owner == email.lower()
                return subject
        except (jwt.PyJWTError, OSError, ValueError, TypeError, OverflowError):
            pass
        return None
