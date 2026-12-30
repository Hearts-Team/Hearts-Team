"""OpenAI와 Bedrock의 모델 호출 실패를 분류한다. 오류 본문은 판단이나 로그에 쓰지 않는다."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from typing import TypeGuard

from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from openai import APIConnectionError, APIStatusError, APITimeoutError


class Failure(Enum):
    THROTTLED = auto()  # 요청 제한. 같은 모델의 후속 호출을 늦춘다.
    OUTAGE = auto()  # 입력에 관계없이 실패하는 일시 장애
    UNCLEAR = auto()  # 특정 입력에서만 실패했을 수도 있다.
    REJECTED = auto()  # 입력 또는 요청 형식 오류
    QUOTA = auto()  # 기다려도 해소되지 않는 결제 한도
    ACCESS = auto()  # 인증, 권한, 모델 접근 오류
    STOP = auto()  # 설정 오류 또는 알 수 없는 예외

    @property
    def retryable(self) -> bool:
        """일시 장애 분류. 사용자 요청의 재전송 가능 여부는 별도로 판단한다."""
        return self in (Failure.THROTTLED, Failure.OUTAGE, Failure.UNCLEAR)

    def can_retry_interactive(self, retries: int) -> bool:
        """사용자 요청에 쓰는 추가 상한. 응답 유실은 이미 과금됐을 수도 있다."""
        if self is Failure.UNCLEAR:
            return retries < 1
        if self is Failure.OUTAGE:
            return retries < 2
        return self is Failure.THROTTLED


_BEDROCK_OPERATIONS = {"Converse", "ConverseStream", "InvokeModel", "InvokeModelWithResponseStream"}
_BILLING = ("insufficient_quota", "billing_hard_limit_reached")
_BEDROCK_FAILURES = {
    "AccessDeniedException": Failure.ACCESS,
    "ExpiredTokenException": Failure.ACCESS,
    "UnrecognizedClientException": Failure.ACCESS,
    "ResourceNotFoundException": Failure.ACCESS,
    "ServiceQuotaExceededException": Failure.STOP,
    "ThrottlingException": Failure.THROTTLED,
    "ServiceUnavailableException": Failure.OUTAGE,
    "ModelNotReadyException": Failure.OUTAGE,
    "ValidationException": Failure.REJECTED,
    "InternalServerException": Failure.UNCLEAR,
    "ModelTimeoutException": Failure.UNCLEAR,
    "ModelErrorException": Failure.UNCLEAR,
}


def diagnostic_code(error: Exception) -> str:
    """제공자가 반환한 임의의 오류 코드나 원문을 남기지 않는다."""
    if isinstance(error, ClientError):
        code = error.response.get("Error", {}).get("Code")
        return code if isinstance(code, str) and code in _BEDROCK_FAILURES else "ClientError"
    if isinstance(error, APIStatusError):
        return f"OPENAI_{classify(error).name}"
    return type(error).__name__


def classify(error: BaseException | None) -> Failure:
    """진단과 전송 허가를 구분한다. 일반 TimeoutError나 취소는 SDK 오류가 아니다."""
    if isinstance(error, (APITimeoutError, HTTPClientError)):
        return Failure.UNCLEAR
    if isinstance(error, (APIConnectionError, BotoConnectionError)):
        return Failure.OUTAGE
    if isinstance(error, APIStatusError):
        if error.code in _BILLING or error.type in _BILLING:
            return Failure.QUOTA
        status = error.status_code
    elif isinstance(error, ClientError) and error.operation_name in _BEDROCK_OPERATIONS:
        code = error.response.get("Error", {}).get("Code")
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        # HTTP 제한을 다른 일시 장애로 해석해 메일 재시도·진단 호출을 보내지 않는다.
        if status == 429:
            return Failure.THROTTLED
        # 424로 감싼 응답은 원래 상태를 쓰고, 인증 실패 등은 400보다 세부 코드를 우선한다.
        if code == "ThrottlingException" and status not in (None, 429):
            # 상충하는 응답은 무과금 거절도, 메일 입력에 따라 달라지는 오류도 아니다.
            if status in (401, 403, 404):
                return Failure.ACCESS
            if status == 408 or (isinstance(status, int) and 500 <= status < 600):
                return Failure.OUTAGE
            return Failure.STOP
        if code == "ModelErrorException":
            if status in (424, None):
                status = error.response.get("originalStatusCode")
                if status is None:
                    return Failure.UNCLEAR
        elif isinstance(code, str) and code in _BEDROCK_FAILURES:
            return _BEDROCK_FAILURES[code]
    else:
        return Failure.STOP
    if status in (401, 403, 404):
        return Failure.ACCESS
    if status == 429:
        return Failure.THROTTLED
    if status in (502, 503, 504):
        return Failure.OUTAGE
    if status in (408, 500):
        return Failure.UNCLEAR
    if status in (400, 413, 422):
        return Failure.REJECTED
    return Failure.STOP


def is_throttled(exc: BaseException | None) -> TypeGuard[ClientError | APIStatusError]:
    return classify(exc) is Failure.THROTTLED


def retry_after(exc: BaseException) -> float:
    if isinstance(exc, APIStatusError):
        headers = exc.response.headers
    elif isinstance(exc, ClientError):
        headers = exc.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    else:
        return 0
    millis = str(headers.get("retry-after-ms", "")).strip()
    minimum = float(millis) / 1000 if millis.replace(".", "", 1).isdecimal() else 0
    value = str(headers.get("retry-after", headers.get("Retry-After", ""))).strip()
    if not value:
        return minimum
    try:
        if value.replace(".", "", 1).isdecimal():
            return max(minimum, float(value))
        return max(minimum, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return minimum
