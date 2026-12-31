"""hearts.v1 JSON 텍스트 한 건을 검증한다. 연결·권한·영수증 상태를 참조하지 않는다."""

import json
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from .messages import AppMessage, ServerMessage

PROTOCOL = "hearts.v1"
type Sender = Literal["app", "server"]
type Message = AppMessage | ServerMessage
_ADAPTERS = {"app": TypeAdapter(AppMessage), "server": TypeAdapter(ServerMessage)}


class InvalidMessage(ValueError):
    """외부에 전달 가능한 오류 분류만 보존한다."""


def _adapter(sender: Sender) -> TypeAdapter:
    if sender not in ("app", "server"):
        raise InvalidMessage("invalid_sender")
    return _ADAPTERS[sender]


def schema(sender: Sender) -> dict:
    """발신자별 JSON Schema. 필드 간 조건은 validate_message에서 추가 대조한다."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"{PROTOCOL} {sender}",
        **_adapter(sender).json_schema(),
    }


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate key")
    return obj


def _dump(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    text.encode("utf-8")  # JSON 이스케이프로 들어온 단독 surrogate도 거부한다.
    return text


def _read_json(text: str) -> object:
    if not isinstance(text, str):
        raise InvalidMessage("expected_text")
    try:
        value = json.loads(text, object_pairs_hook=_unique_object)
        _dump(value)  # NaN, Infinity, 지수 오버플로, 잘못된 유니코드를 함께 검사한다.
        return value
    except (ValueError, RecursionError, OverflowError):
        pass
    # JSONDecodeError와 ValidationError에 수신 본문이 있으므로 예외 체인도 남기지 않는다.
    raise InvalidMessage("invalid_json")


def validate_message(text: str, *, sender: Sender) -> Message:
    adapter = _adapter(sender)
    _read_json(text)  # Pydantic이 중복 키를 하나로 합치기 전에 검사한다.
    try:
        # 중첩된 기존 카드도 엄격히 검사하되 JSON 배열은 튜플 필드로 읽을 수 있다.
        return adapter.validate_json(text, strict=True)
    except (ValidationError, RecursionError, OverflowError):
        pass
    raise InvalidMessage("invalid_message")


def encode_message(message: Message, *, sender: Sender) -> str:
    """생략된 필드를 추가하지 않는다. 전송 직전 방향과 중첩 값도 다시 확인한다."""
    adapter = _adapter(sender)
    try:
        # JSON으로 바꾸면 정수 키 1과 문자열 키 "1"이 충돌하므로 변환 전에 검사한다.
        data = message.model_dump(mode="python", exclude_unset=True, warnings=False)
        adapter.validate_python(data, strict=True)
        return _dump(data)
    except (ValueError, TypeError, RecursionError, OverflowError):
        pass
    raise InvalidMessage("invalid_message")
