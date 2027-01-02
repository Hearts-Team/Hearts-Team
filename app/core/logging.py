"""실행별 JSON 로그. 원문을 가리는 대신 허용한 값만 새 레코드로 만든다."""

import asyncio
import json
import logging
import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, NonNegativeFloat, NonNegativeInt, PositiveInt

from app.contracts import ToolOutcome
from app.contracts.interfaces import StepStop

from .config import BEDROCK_PRESETS, LUNA_MODEL_ID, OPENAI_MODEL_ID, ModelRole

logger = logging.getLogger("uvicorn.error.hearts.events")
# 남긴 로그와, 로그에는 남지 않는 도구나 응답 형식의 원래 이름을 받는다. 이름은 그대로 저장하지 않는다.
observers: list[Callable[[dict[str, Any], str | None], None]] = []
SCHEMA = "hearts.run.v1"
_TOOLS = {
    "get_schedule",
    "web_search",
    "find_nearby_places",
    "show_on_map",
    "show_current_location",
    "browser_use",
    "make_phone_call",
    "update_calendar_event",
}
_MODELS = {OPENAI_MODEL_ID, LUNA_MODEL_ID, *BEDROCK_PRESETS.values(), "apac.amazon.nova-lite-v1:0"}
# 기기 화면이나 모델 안내 문구를 읽지 않고 서버가 확정한 종료 사유만 분류한다.
MOBILE_FAILURE_CODES = {
    ("model", "handoff"): "model_handoff",
    ("device", "receipt_unknown"): "device_receipt_unknown",
    ("device", "empty_screen"): "device_empty_screen",
    ("server", "sensitive_screen"): "server_sensitive_screen",
    ("server", "unknown_target"): "server_unknown_target",
    ("server", "wrong_action"): "server_wrong_action",
    ("server", "repeated_action"): "server_repeated_action",
    ("server", "validation_failed"): "server_validation_failed",
    ("server", "handoff"): "server_handoff",
    ("system", "model_error"): "system_model_error",
    ("system", "no_decision"): "system_no_decision",
    ("system", "command_limit"): "system_command_limit",
    ("system", "time_limit"): "system_time_limit",
}
_CODES = {
    *MOBILE_FAILURE_CODES.values(),
    "BUDGET_EXCEEDED",
    "QUEUE_TIMEOUT",
    "RETRY_EXHAUSTED",
    "MODEL_UNAVAILABLE",
    "OPENAI_ACCESS",
    "OPENAI_THROTTLED",
    "OPENAI_QUOTA",
    "BEDROCK_THROTTLED",
    "TIMEOUT",
    "API_HTTP_ERROR",
    "API_NETWORK_ERROR",
    "API_RESPONSE_ERROR",
    "STEP_STOP",
    "SAVE_FAILED",
    "CLEANUP_FAILED",
    "run",
    "daily",
    "key_daily",
    "user_daily",
    "policy_unavailable",
    "reservation_mismatch",
    "period_changed",
    "background",
    "invalid_estimate",
    "ledger_unavailable",
    "unknown_price_or_limit",
}
# 병렬 도구와 하위 모델 호출을 연결한다. 다른 실행에 상위 호출을 물려주지 않는다.
_parent: ContextVar[tuple[UUID, UUID] | None] = ContextVar("log_parent", default=None)

type Stage = Literal[
    "task",
    "model",
    "tool",
    "llm",
    "approval",
    "clarification",
    "plan",
    "action",
    "verify",
    "checkpoint",
    "cleanup",
    "activity",
    "settlement",
    "budget",
    "memory",
    "memory_load",
    "memory_write",
    "public_select",
    "speech",
    "phone_dial",
    "phone_result_wait",
    "device_response_wait",
    "search_api_wait",
    "public_api_wait",
    "calendar_api_wait",
    "slot_reacquire_wait",
    "scheduler",
    "collect",
    "mail_classify",
    "mail_group",
    "mail_compare",
    "check_time",
    "decision_7c",
]
type Status = Literal[
    "started",
    "completed",
    "failed",
    "cancelled",
    "suspended",
    "restored",
    "resumed",
    "waiting",
    "approved",
    "rejected",
    "expired",
    "answered",
    "reopened",
    "recovering",
    "interrupted",
    "deferred",
    "warning",
    "exhausted",
    "queue_timeout",
    "throttled",
    "stopped",
]


def log_key_id(verified_id: UUID) -> UUID | None:
    """인증을 마친 키 행 UUID만 사용한다. API 키·소유자·키 해시는 받지 않는다."""
    if os.getenv("HEARTS_LOG_KEY_ID") == "1":
        return uuid5(verified_id, "hearts.log.key.v1")
    return None


class _Fields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    run_id: UUID
    task_id: UUID
    segment_id: UUID
    sequence: PositiveInt
    parent_call_id: UUID | None = None
    key_id: UUID | None = None
    stage: Stage
    status: Status
    call_id: UUID | None = None
    call_index: PositiveInt | None = None
    step: PositiveInt | None = None
    duration_ms: NonNegativeFloat | None = None
    tool_outcome: ToolOutcome | None = None
    role: ModelRole | None = None
    attempt: NonNegativeInt | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cost_nano_usd: NonNegativeInt | None = None
    wait_ms: NonNegativeFloat | None = None
    sdk_ms: NonNegativeFloat | None = None


@dataclass
class PhaseResult:
    """바깥 기한의 만료와 사용자 중단을 구분해 기록한다."""

    status: Status = "completed"
    error_code: str | None = None
    deadline: asyncio.Timeout | None = None


class RunLog:
    """실행의 이벤트 루프에서 동기적으로 기록한다. SSE의 공개 순번과 독립적이다."""

    def __init__(
        self,
        run_id: UUID,
        task_id: UUID,
        *,
        key_id: UUID | None = None,
        sequence: int = 0,
        mock: bool = False,
    ):
        self.run_id = run_id
        self.task_id = task_id
        self.key_id = key_id
        self.sequence = sequence
        # 가짜 모델의 시간이 실제 사용 수치에 섞이지 않게 로그만 남긴다.
        self.mock = mock
        # 강제 종료 시 마지막 저장 이후의 순번은 복원할 수 없다.
        self.segment_id = uuid4()

    def call_id(self, stage: str, index: int) -> UUID:
        # 제공자나 도구가 반환한 문자열 ID는 기록하지 않는다.
        return uuid5(self.run_id, f"{stage}:{index}")

    def call(self, stage: str, index: int):
        return self.parent(self.call_id(stage, index))

    @contextmanager
    def parent(self, call_id: UUID):
        token = _parent.set((self.run_id, call_id))
        try:
            yield
        finally:
            _parent.reset(token)

    @property
    def parent_call_id(self) -> UUID | None:
        pair = _parent.get()
        return pair[1] if pair and pair[0] == self.run_id else None

    def event(
        self,
        stage: Stage,
        status: Status,
        *,
        tool_name=None,
        model_id=None,
        error_code=None,
        answer: str | None = None,
        **fields,
    ) -> None:
        """단계와 상태는 고정값만 사용한다. 로그 기록 실패가 실행·정산을 바꾸지 않는다.

        answer는 모델에 요청한 응답 형식의 이름이다. 로그에 남기지 않고 observers에만 전달한다.
        """
        try:
            data = _Fields(
                run_id=self.run_id,
                task_id=self.task_id,
                segment_id=self.segment_id,
                sequence=self.sequence + 1,
                parent_call_id=self.parent_call_id,
                key_id=self.key_id if os.getenv("HEARTS_LOG_KEY_ID") == "1" else None,
                stage=stage,
                status=status,
                **fields,
            ).model_dump(mode="json", exclude_none=True)
            for name, value, allowed in (
                ("tool_name", tool_name, _TOOLS),
                ("model_id", model_id, _MODELS),
                ("error_code", error_code, _CODES),
            ):
                if value is not None:
                    data[name] = value if type(value) is str and value in allowed else "other"
            # 등록된 공공 API의 상세 이름은 사용자의 관심사를 드러낼 수 있다.
            if type(tool_name) is str and tool_name.startswith("kr_"):
                data["tool_name"] = "public_data"
            if status == "failed":
                data.setdefault("error_code", "unknown")
            self.sequence += 1
            record = {"schema": SCHEMA, "at": datetime.now(UTC).isoformat(), **data}
            level = (
                logging.WARNING
                if status in {"failed", "deferred", "warning", "exhausted"}
                else logging.INFO
            )
            logger.log(level, "%s", json.dumps(record, separators=(",", ":"), allow_nan=False))
            if not self.mock:
                name = tool_name if type(tool_name) is str else answer
                for observe in observers:
                    observe(record, name)
        except Exception:
            # 검증 예외에도 입력값이 들어갈 수 있다. 본문이나 traceback을 출력하지 않는다.
            return

    @contextmanager
    def phase(self, stage: Stage, *, step: int | None = None, result: PhaseResult | None = None):
        """시작과 종료를 짝짓고, 본문의 호출을 이 단계의 하위로 기록한다."""
        started = monotonic()
        call_id = uuid4()
        self.event(stage, "started", step=step, call_id=call_id)
        status = "interrupted"
        error_code = None
        try:
            with self.parent(call_id):
                yield call_id
            status = result.status if result else "completed"
            error_code = result.error_code if result else None
        except asyncio.CancelledError:
            # 바깥 timeout 블록이 예외를 변환하기 전에 안쪽 대기가 먼저 닫힌다.
            if result and result.deadline and result.deadline.expired():
                status, error_code = "failed", "TIMEOUT"
            else:
                status = "cancelled"
            raise
        except StepStop:
            status, error_code = "stopped", "STEP_STOP"
            raise
        except TimeoutError:
            status, error_code = "failed", "TIMEOUT"
            raise
        except Exception:
            status = "failed"
            error_code = result.error_code if result else None
            raise
        finally:
            self.event(
                stage,
                status,
                error_code=error_code,
                call_id=call_id,
                duration_ms=round((monotonic() - started) * 1000, 3),
                step=step,
            )
