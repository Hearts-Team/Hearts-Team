"""한 업무를 실행하는 중에 발생하는 이벤트. 외부 서비스의 Event와 구분한다."""

from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, Field, NonNegativeFloat, NonNegativeInt, PositiveInt

from ._base import Contract, NonBlank
from .result import ToolOutcome


class AgentEventType(StrEnum):
    TASK_STARTED = "task_started"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    MODEL_STARTED = "model_started"
    MODEL_COMPLETED = "model_completed"
    MODEL_FAILED = "model_failed"
    MODEL_CANCELLED = "model_cancelled"
    TOOL_STARTED = "tool_started"
    TOOL_COMPLETED = "tool_completed"
    TOOL_FAILED = "tool_failed"
    TOOL_CANCELLED = "tool_cancelled"


class ModelUsage(Contract, frozen=True):
    model_id: NonBlank
    region: NonBlank
    requests: NonNegativeInt
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    estimated_cost_usd: NonNegativeFloat | None


class RoleUsage(ModelUsage, frozen=True):
    role: NonBlank
    retries: NonNegativeInt


class BedrockUsage(Contract, frozen=True):
    """agent_calls는 Memory·브라우저 외 최초 요청, retries는 모든 역할의 추가 전송이다."""

    agent_calls: NonNegativeInt
    browser_calls: NonNegativeInt
    memory_calls: NonNegativeInt = 0
    retries: NonNegativeInt
    total_requests: NonNegativeInt
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    estimated_cost_usd: NonNegativeFloat | None
    models: tuple[ModelUsage, ...]
    roles: tuple[RoleUsage, ...] | None = None
    # OpenAI 캐시 할인이 미확인일 때만 제공하는 표시용 표준 단가 환산액.
    standard_cost_usd: NonNegativeFloat | None = Field(default=None, exclude_if=lambda v: v is None)


class BedrockTiming(Contract, frozen=True):
    """실행 중 각 전송 시도에서 관측한 시간의 합계. 한 대기 구간은 한 번만 센다."""

    shared_wait_ms: NonNegativeFloat
    retry_wait_ms: NonNegativeFloat
    queue_wait_ms: NonNegativeFloat
    sdk_response_ms: NonNegativeFloat


class AgentEvent(Contract, frozen=True):
    task_id: UUID
    run_id: UUID
    sequence: PositiveInt
    event_type: AgentEventType
    occurred_at: AwareDatetime
    duration_ms: NonNegativeFloat | None = None

    # 모델과 도구 각각의 호출 순번. 병렬 도구도 시작과 종료를 짝지을 수 있다.
    call_index: PositiveInt | None = None
    tool_name: NonBlank | None = None
    # event_type은 실행 상태다. 도구 종료 시 확인한 업무 결과만 별도로 남긴다.
    tool_outcome: ToolOutcome | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None

    # 업무 종료 시점의 요약
    model_calls: NonNegativeInt | None = None
    tool_calls: NonNegativeInt | None = None
    bedrock: BedrockUsage | None = None
    bedrock_timing: BedrockTiming | None = None
    failure: NonBlank | None = None
    failure_code: NonBlank | None = None
