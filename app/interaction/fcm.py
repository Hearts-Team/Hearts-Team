"""FCM HTTP v1. 서비스 계정으로 짧은 수명의 접근 토큰을 받아 공통 참조만 전송한다."""

import json
import os
import re
from datetime import timedelta
from pathlib import Path
from time import time

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.contracts import PushNotification

from .push_failure import InvalidDevice, SendFailed, known, retry_after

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


def _failure(response: httpx.Response, *, issued: bool) -> SendFailed:
    """https://firebase.google.com/docs/cloud-messaging/scale-fcm 의 재시도 기준을 따른다."""
    status, code = response.status_code, _code(response)
    if status == 404 and code == "UNREGISTERED":
        return InvalidDevice(status, code)
    if status == 429 or status >= 500:
        least = timedelta(seconds=60 if status == 429 else 30)
        return SendFailed(status, code, least=least, after=retry_after(response))
    # 다른 앱의 토큰을 등록한 기기 하나 때문에 플랫폼 전체를 멈추지 않는다.
    foreign = {"SENDER_ID_MISMATCH", "THIRD_PARTY_AUTH_ERROR", "THIRD_PARTY_PERMISSION_DENIED"}
    if status in (400, 404) or code in foreign:
        return SendFailed(status, code, "rejected")
    # 보관하던 접근 토큰만 일찍 무효가 됐을 수 있다. 새로 발급한 토큰도 거절되면 설정 문제다.
    if status == 403 or (status == 401 and issued):
        return SendFailed(status, code, "config")
    return SendFailed(status, code)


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

    async def _authenticate(self, now: int) -> bool:
        """이번에 접근 토큰을 새로 발급했으면 True를 돌려준다."""
        if self._access and now < self._until:
            return False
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
        status = response.status_code
        if status != 200:
            outcome = "retry" if status == 429 or status >= 500 else "config"
            raise SendFailed(status, _code(response), outcome, after=retry_after(response))
        credentials = response.json()
        token = credentials["access_token"]
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            raise ValueError
        self._until = now + min(3600, int(credentials["expires_in"])) - 60
        self._access = token
        return True

    async def send(self, token: str, push: PushNotification) -> None:
        """접수하지 않으면 SendFailed, 접수 여부를 모르면 TimeoutError를 낸다."""
        now, expires = int(time()), int(push.expires_at.timestamp())
        if expires <= now:
            raise SendFailed(code="expired", outcome="rejected")
        if not re.fullmatch(r"[A-Za-z0-9_:.=-]{16,4096}", token):
            raise SendFailed(code="token_format", outcome="rejected")
        try:
            issued = await self._authenticate(now)
            ttl = min(expires - int(time()), 28 * 86400)
            if ttl <= 0:
                raise SendFailed(code="expired", outcome="rejected")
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
            if response.status_code != 200:
                if response.status_code == 401:
                    self._until = 0
                raise _failure(response, issued=issued)
            if not response.json().get("name"):
                raise ValueError
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.HTTPError:
            # 요청을 보낸 뒤 끊겼을 수 있다.
            raise SendFailed(code="network", outcome="unknown") from None
        except jwt.PyJWTError:
            raise SendFailed(code="signing", outcome="config") from None
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            raise SendFailed(200, "bad_response", "unknown") from None

    async def close(self):
        self._access = ""
        await self._http.aclose()
