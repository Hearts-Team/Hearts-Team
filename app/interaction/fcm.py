"""FCM HTTP v1. 서비스 계정으로 짧은 수명의 접근 토큰을 받아 공통 참조만 전송한다."""

import json
import os
import re
from pathlib import Path
from time import time

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.contracts import PushNotification

from .push_failure import InvalidDevice, SendFailed, known

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
CODES = frozenset(
    (
        # https://firebase.google.com/docs/cloud-messaging/error-codes
        "UNSPECIFIED_ERROR INVALID_ARGUMENT UNREGISTERED SENDER_ID_MISMATCH QUOTA_EXCEEDED "
        "UNAVAILABLE INTERNAL THIRD_PARTY_AUTH_ERROR THIRD_PARTY_PERMISSION_DENIED "
        # 상세 코드가 없을 때 쓰는 Google API 공통 상태
        "UNAUTHENTICATED PERMISSION_DENIED NOT_FOUND RESOURCE_EXHAUSTED FAILED_PRECONDITION "
        "DEADLINE_EXCEEDED "
        # 접근 토큰 발급. https://developers.google.com/identity/protocols/oauth2/service-account
        "unauthorized_client access_denied admin_policy_enforced invalid_client deleted_client "
        "invalid_grant invalid_scope disabled_client org_internal"
    ).split()
)


def _code(response: httpx.Response) -> str:
    """상세 코드, 공통 상태 순으로 고른다. 토큰 발급 오류는 error가 문자열이다."""
    try:
        error = response.json()["error"]
        found = [error]
        if isinstance(error, dict):
            found = [item.get("errorCode") for item in error.get("details", [])]
            found.append(error.get("status"))
    except (ValueError, KeyError, TypeError, AttributeError):
        return "other"
    codes = (known(value, CODES) for value in found)
    return next((code for code in codes if code != "other"), "other")


class FCM:
    def __init__(self, project, email, signing_key, *, transport=None):
        self._endpoint = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
        self._email, self._key = email, signing_key
        self._access = ""
        self._until = 0
        self._http = httpx.AsyncClient(
            transport=transport, timeout=5, trust_env=False, follow_redirects=False
        )

    @classmethod
    def from_env(cls, *, transport=None) -> "FCM | None":
        path = os.getenv("HEARTS_FCM_KEY_FILE", "").strip()
        if not path:
            return None
        try:
            data = json.loads(Path(path).read_bytes())
            project, email = data["project_id"], data["client_email"]
            if (
                data["type"] != "service_account"
                or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project)
                or not re.fullmatch(r"[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+\.gserviceaccount\.com", email)
            ):
                raise ValueError
            key = load_pem_private_key(data["private_key"].encode(), password=None)
            if not isinstance(key, RSAPrivateKey):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError, UnsupportedAlgorithm):
            raise ValueError("FCM 서비스 계정 키 파일을 확인하세요.") from None
        return cls(project, email, key, transport=transport)

    async def _authenticate(self, now: int) -> None:
        if self._access and now < self._until:
            return
        assertion = jwt.encode(
            {
                "iss": self._email,
                "scope": SCOPE,
                "aud": TOKEN_URL,
                "iat": now,
                "exp": now + 3600,
            },
            self._key,
            algorithm="RS256",
        )
        response = await self._http.post(
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
        )
        if response.status_code != 200:
            raise SendFailed(response.status_code, _code(response))
        credentials = response.json()
        token = credentials["access_token"]
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError
        self._until = now + min(3600, int(credentials["expires_in"])) - 60
        self._access = token

    async def send(self, token: str, push: PushNotification) -> None:
        """접수하지 않으면 SendFailed, 접수 여부를 모르면 TimeoutError를 낸다."""
        now, expires = int(time()), int(push.expires_at.timestamp())
        if expires <= now:
            raise SendFailed(code="expired")
        if not re.fullmatch(r"[A-Za-z0-9_:.=-]{16,4096}", token):
            raise SendFailed(code="token_format")
        try:
            await self._authenticate(now)
            ttl = min(expires - int(time()), 28 * 86400)
            if ttl <= 0:
                raise SendFailed(code="expired")
            message = {
                "token": token,
                "notification": {"body": "Hearts에 새 소식이 있어요."},
                "data": push.model_dump(mode="json"),
                "android": {
                    "ttl": f"{ttl}s",
                    "notification": {"tag": f"{push.kind}-{push.reference_id}"},
                },
            }
            response = await self._http.post(
                self._endpoint,
                headers={"Authorization": "Bearer " + self._access},
                json={"message": message},
            )
            status = response.status_code
            if status == 200:
                if not response.json().get("name"):
                    raise ValueError
                return
            code = _code(response)
            if status == 401:
                self._until = 0
            if status == 404 and code == "UNREGISTERED":
                raise InvalidDevice(status, code)
            raise SendFailed(status, code)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.HTTPError:
            raise SendFailed(code="network") from None
        except jwt.PyJWTError:
            raise SendFailed(code="signing") from None
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            raise SendFailed(200, "bad_response") from None

    async def close(self):
        self._access = ""
        await self._http.aclose()
