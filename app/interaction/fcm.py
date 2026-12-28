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

from .apns import InvalidDevice

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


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
        if self._access and now < self._until:
            return True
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
            return False
        credentials = response.json()
        token = credentials["access_token"]
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
            return False
        self._until = now + min(3600, int(credentials["expires_in"])) - 60
        self._access = token
        return True

    async def send(self, token: str, push: PushNotification) -> bool:
        now, expires = int(time()), int(push.expires_at.timestamp())
        if expires <= now or not re.fullmatch(r"[A-Za-z0-9_:.=-]{16,4096}", token):
            return False
        try:
            if not await self._authenticate(now):
                return False
            ttl = min(expires - int(time()), 28 * 86400)
            if ttl <= 0:
                return False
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
            if response.status_code == 401:
                self._until = 0
            if response.status_code == 404:
                details = response.json()["error"].get("details", [])
                if any(item.get("errorCode") == "UNREGISTERED" for item in details):
                    raise InvalidDevice
            return response.status_code == 200 and bool(response.json().get("name"))
        except httpx.TimeoutException:
            raise TimeoutError from None
        except (
            httpx.HTTPError,
            jwt.PyJWTError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
        ):
            return False

    async def close(self):
        self._access = ""
        await self._http.aclose()
