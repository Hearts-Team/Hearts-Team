"""iOS APNs 전송. 접수와 기기 도착은 구분한다."""

import logging
import os
import re
from contextvars import ContextVar
from pathlib import Path
from time import time

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, EllipticCurvePrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from app.contracts import PushNotification

from .push_failure import InvalidDevice, SendFailed, known

# https://developer.apple.com/documentation/usernotifications/handling-notification-responses-from-apns
REASONS = frozenset(
    (
        "BadCollapseId BadDeviceToken BadExpirationDate BadMessageId BadPriority BadTopic "
        "DeviceTokenNotForTopic DuplicateHeaders IdleTimeout InvalidPushType MissingDeviceToken "
        "MissingTopic PayloadEmpty TopicDisallowed BadCertificate BadCertificateEnvironment "
        "ExpiredProviderToken Forbidden InvalidProviderToken MissingProviderToken "
        "UnrelatedKeyIdInToken BadEnvironmentKeyIdInToken BadPath MethodNotAllowed ExpiredToken "
        "Unregistered PayloadTooLarge TooManyProviderTokenUpdates TooManyRequests "
        "InternalServerError ServiceUnavailable Shutdown"
    ).split()
)
_sending = ContextVar("hearts_apns_sending", default=False)


def _outside_apns(_record):
    return not _sending.get()


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "other"
    return known(body.get("reason") if isinstance(body, dict) else None, REASONS)


class APNs:
    def __init__(self, team, kid, key, topic, *, sandbox=False, transport=None):
        self._team, self._kid, self._key, self._topic = team, kid, key, topic
        self._issued = 0
        self._jwt = ""
        # 이 작업에서만 HTTP 요청 경로의 기기 토큰과 HTTP/2 헤더 기록을 막는다.
        for name in ("httpx", "httpcore.http2", "hpack.hpack", "hpack.table"):
            logging.getLogger(name).addFilter(_outside_apns)
        self._http = httpx.AsyncClient(
            base_url="https://api.sandbox.push.apple.com"
            if sandbox
            else "https://api.push.apple.com",
            http1=False,
            http2=True,
            timeout=5,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    @classmethod
    def from_env(cls, *, transport: httpx.AsyncBaseTransport | None = None) -> "APNs | None":
        team, kid, path, topic = (
            os.getenv("HEARTS_APNS_" + name, "").strip()
            for name in ("TEAM_ID", "KEY_ID", "KEY_FILE", "TOPIC")
        )
        if not any((team, kid, path, topic)):
            return None
        if not (
            re.fullmatch(r"[A-Z0-9]{10}", team)
            and re.fullmatch(r"[A-Z0-9]{10}", kid)
            and path
            and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", topic)
        ):
            raise ValueError("APNs 설정 4개를 모두 확인하세요.")
        try:
            key = load_pem_private_key(Path(path).read_bytes(), password=None)
        except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
            raise ValueError("APNs 서명 키를 읽지 못했습니다.") from None
        if not isinstance(key, EllipticCurvePrivateKey) or not isinstance(key.curve, SECP256R1):
            raise ValueError("APNs 서명 키의 형식을 확인하세요.")
        environment = os.getenv("HEARTS_APNS_ENVIRONMENT", "production").strip()
        if environment not in {"production", "sandbox"}:
            raise ValueError("APNs 환경은 production 또는 sandbox입니다.")
        return cls(team, kid, key, topic, sandbox=environment == "sandbox", transport=transport)

    async def send(self, token: str, push: PushNotification) -> None:
        """접수하지 않으면 SendFailed, 접수 여부를 모르면 TimeoutError를 낸다."""
        now = int(time())
        expires = int(push.expires_at.timestamp())
        if expires <= now:
            raise SendFailed(code="expired")
        if not re.fullmatch(r"(?:[a-fA-F0-9]{2}){16,2048}", token):
            raise SendFailed(code="token_format")
        marker = _sending.set(True)
        try:
            if not self._jwt or not 0 <= now - self._issued < 45 * 60:
                self._jwt = jwt.encode(
                    {"iss": self._team, "iat": now},
                    self._key,
                    algorithm="ES256",
                    headers={"kid": self._kid},
                )
                self._issued = now
            response = await self._http.post(
                "/3/device/" + token,
                headers={
                    "authorization": "bearer " + self._jwt,
                    "apns-topic": self._topic,
                    "apns-push-type": "alert",
                    "apns-expiration": str(expires),
                    "apns-collapse-id": f"{push.kind}-{push.reference_id}",
                },
                json={
                    "aps": {"alert": "Hearts에 새 소식이 있어요.", "sound": "default"},
                    **push.model_dump(mode="json", include={"kind", "reference_id", "expires_at"}),
                },
            )
            status = response.status_code
            if status == 200:
                return
            reason = _reason(response)
            if status == 410 or (status == 400 and reason == "BadDeviceToken"):
                raise InvalidDevice(status, reason)
            raise SendFailed(status, reason)
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.HTTPError:
            raise SendFailed(code="network") from None
        except jwt.PyJWTError:
            raise SendFailed(code="signing") from None
        finally:
            _sending.reset(marker)

    async def close(self) -> None:
        await self._http.aclose()
