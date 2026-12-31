"""종료 근거를 확인하는 Gateway의 단일 전송 경로. 외부로 내보낼 접수증을 만들지 않는다."""

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, auto

from botocore.exceptions import ClientError
from openai import APIStatusError
from pydantic import BaseModel, ValidationError

from . import gateway
from .bedrock_limiter import BedrockQueueTimeout, check_before_send, verify_evidence, wait_scope
from .budget import BudgetExceeded
from .config import MAIL_ROLES, ModelRole
from .llm_recovery import Failure, classify, diagnostic_code
from .usage import current_step_attempted


@dataclass
class Submission:
    """이 작업 안에서 관찰한 송신 가능성. 업체 접수·과금이나 실행권을 증명하지 않는다."""

    attempted: bool = False
    rejected: bool = False


_observer: ContextVar[Submission | None] = ContextVar("structured_submission", default=None)


@contextmanager
def observe_submission():
    """서로 다른 판단의 통계를 합산하지 않고 이 대기의 취소·후속 실패만 추적한다."""
    parent = _observer.get()
    state = Submission()
    token = _observer.set(state)
    try:
        yield state
    finally:
        _observer.reset(token)
        if parent is not None:
            parent.attempted |= state.attempted
            parent.rejected |= state.rejected


class StructuredFailure(Enum):
    CUT_OFF = auto()
    BAD_FORMAT = auto()
    REJECTED = auto()
    TOO_LARGE = auto()
    NO_RESPONSE = auto()


class ModelUnavailable(Exception):
    """미송신이 확실한 경우에만 다음 회차에서 첫 시도를 할 수 있다."""

    def __init__(self, code: str, *, unsent: bool = False):
        super().__init__(code)
        self.unsent = unsent


def _error_code(error: Exception) -> str:
    if isinstance(error, BudgetExceeded):
        return f"budget_{error}"
    return diagnostic_code(error)


def _format_problem(error: Exception | None, schema: type[BaseModel]) -> str:
    """모델이 보낸 임의 키와 값은 기록하지 않는다."""
    if isinstance(error, ValidationError):
        found = error.errors(include_input=False, include_url=False, include_context=False)
        fields = schema.model_fields
        return ", ".join(
            f"{e['loc'][0] if e['loc'] and e['loc'][0] in fields else '전체'}={e['type']}"
            for e in found
        )
    return "형식 확인 불가"


def _conflicting_output(raw, schema: type[BaseModel]) -> bool:
    """SDK가 첫 호출만 파싱해도 미완료·거절·복수 호출을 정상 판단으로 쓰지 않는다."""
    meta = raw.response_metadata
    if (
        meta.get("incomplete_details") is not None
        or meta.get("normalized_finish_reason") == "refusal"
        or getattr(raw, "additional_kwargs", {}).get("refusal") is not None
        or getattr(raw, "invalid_tool_calls", None)
    ):
        return True
    calls = getattr(raw, "tool_calls", ())
    if calls and (len(calls) != 1 or calls[0].get("name") != schema.__name__):
        return True
    content = getattr(raw, "content", None)
    if not isinstance(content, list):
        return False
    blocks = [
        block
        for block in content
        if isinstance(block, dict)
        and block.get("type") not in ("text", "reasoning", "reasoning_content")
    ]
    if len(blocks) != 1 or blocks[0].get("name") != schema.__name__:
        return True
    block = blocks[0]
    if meta.get("status") == "completed":
        return (
            block.get("type") != "function_call"
            or block.get("status") != "completed"
            or not calls
            or block.get("call_id") != calls[0].get("id")
        )
    return block.get("type") != "tool_use" or not calls or block.get("id") != calls[0].get("id")


def _checked[T: BaseModel](reply, schema: type[T]) -> T | StructuredFailure:
    # SDK가 일부를 파싱했다 해도 종료 근거를 먼저 확인한다.
    if not isinstance(reply, dict):
        return StructuredFailure.NO_RESPONSE
    raw = reply.get("raw")
    meta = getattr(raw, "response_metadata", None)
    if not isinstance(meta, dict):
        return StructuredFailure.NO_RESPONSE
    stop, status = meta.get("stopReason"), meta.get("status")
    if stop == "max_tokens" or status == "incomplete":
        return StructuredFailure.CUT_OFF
    if not (
        (stop in ("tool_use", "end_turn", "stop_sequence") and status is None)
        or (status == "completed" and stop is None)
    ):
        return StructuredFailure.NO_RESPONSE
    if _conflicting_output(raw, schema):
        return StructuredFailure.NO_RESPONSE
    value, error = reply.get("parsed"), reply.get("parsing_error")
    if isinstance(value, schema) and error is None:
        return value
    logging.getLogger(__name__).warning(
        "%s의 형식이 틀린 답: %s", schema.__name__, _format_problem(error, schema)
    )
    return StructuredFailure.BAD_FORMAT


class NoticeGateway:
    """기존 단일 서버의 B01 등록부. 형식은 서버가 연결하고 호출자는 출력을 바꿀 수 없다."""

    def __init__(self, *, meaning, match, clash, notice_reading, reading):
        self._outputs = {
            (ModelRole.MAIL_CLASSIFY, meaning): "event_class",
            (ModelRole.MAIL_GROUP, match): "event_match",
            (ModelRole.MAIL_COMPARE, clash): "conflict_candidate",
            # 기존 로컬 알림 용도 06~08은 원격 송신 대상으로 등록하지 않는다.
            (ModelRole.NOTICE_READ, notice_reading): "notice_extract",
            (ModelRole.NOTICE_READ, reading): "notice_judge",
            (ModelRole.NOTICE_READ, match): "notice_match",
        }
        if len(self._outputs) != 6:
            raise ValueError("중복된 소식 판단 수신 형식입니다.")

    async def structured_once[T: BaseModel](
        self, *, role: ModelRole, schema: type[T], messages: list[tuple[str, str]], model=None
    ) -> T | StructuredFailure:
        output = self._outputs.get((role, schema))
        if not isinstance(role, ModelRole) or output is None:
            raise ValueError("등록되지 않은 소식 판단 역할과 응답 형식입니다.")
        if not isinstance(messages, list):
            raise TypeError("선별한 메시지 목록이 필요합니다.")
        return await _send_once(role, output, schema, messages, model)


def _too_large(error: Exception) -> bool:
    if isinstance(error, APIStatusError):
        return error.status_code == 413
    if isinstance(error, ClientError):
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return status == 413 or (status == 424 and error.response.get("originalStatusCode") == 413)
    return False


async def _send_once[T: BaseModel](
    role: ModelRole, output: str, schema: type[T], messages: list[tuple[str, str]], model
) -> T | StructuredFailure:
    with gateway.step(role, answer=schema) as usage, observe_submission() as observation:
        try:
            chat = await gateway.resolve(role, model)
            cache = model is None and usage.background and role in MAIL_ROLES
            key = (asyncio.get_running_loop(), role, output, schema, id(chat))
            chain = usage.structured_outputs.get(key) if cache else None
            if chain is None:
                if chat is not model:
                    # 같은 SDK가 다른 역할과 공유될 수 있어 원본의 설정을 바꾸지 않는다.
                    limit = 8192 if model is None else model.max_tokens
                    chat = chat.model_copy(update={"max_tokens": limit})
                chain = chat.with_structured_output(schema, include_raw=True)
                if cache:
                    usage.structured_outputs[key] = chain
        except Exception as error:
            raise ModelUnavailable(_error_code(error), unsent=True) from None
        try:
            # 호출자의 입력 생성 함수나 전송 옵션은 받지 않는다.
            with wait_scope():
                check_before_send()
                reply = await chain.ainvoke(messages)
                observation.attempted = True
                await verify_evidence()
        except (BudgetExceeded, BedrockQueueTimeout) as error:
            raise ModelUnavailable(
                _error_code(error), unsent=not current_step_attempted()
            ) from None
        except Exception as error:
            observation.attempted = True
            kind = classify(error)
            if kind is Failure.REJECTED:
                if _too_large(error):
                    return StructuredFailure.TOO_LARGE
                # 400은 모델 설정과 자료 중 무엇이 원인인지 알 수 없다.
                observation.rejected = True
                return StructuredFailure.REJECTED
            if kind is Failure.UNCLEAR or isinstance(error, TimeoutError):
                return StructuredFailure.NO_RESPONSE
            raise ModelUnavailable(_error_code(error)) from None
        finally:
            # 취소는 전파한다. SDK가 실제로 차단한 요청은 이 단계의 전송 수에서 빠진다.
            observation.attempted |= current_step_attempted()
        return _checked(reply, schema)
