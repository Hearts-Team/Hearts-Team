"""한 업무를 실행하는 중에 발생하는 이벤트. 외부 서비스의 Event와 구분한다."""

from enum import StrEnum
from typing import Literal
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


class _TokenUsage(Contract, frozen=True):
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    estimated_cost_usd: NonNegativeFloat | None
    # 입력 합계의 부분집합이다. 이전 실행에서 수량을 알 수 없으면 생략한다.
    cache_read_tokens: NonNegativeInt | None = Field(default=None, exclude_if=lambda v: v is None)
    cache_write_tokens: NonNegativeInt | None = Field(default=None, exclude_if=lambda v: v is None)
    standard_cost_usd: NonNegativeFloat | None = Field(default=None, exclude_if=lambda v: v is None)
    # 일반 단가 환산액에서 캐시 적용액을 뺀 값. 쓰기 비용 때문에 음수일 수 있다.
    cache_savings_usd: float | None = Field(default=None, exclude_if=lambda v: v is None)


class ModelUsage(_TokenUsage, frozen=True):
    model_id: NonBlank
    region: NonBlank
    requests: NonNegativeInt


class RoleUsage(ModelUsage, frozen=True):
    role: NonBlank
    retries: NonNegativeInt


class BedrockUsage(_TokenUsage, frozen=True):
    """agent_calls는 Memory·브라우저 외 최초 요청, retries는 모든 역할의 추가 전송이다."""

    agent_calls: NonNegativeInt
    browser_calls: NonNegativeInt
    memory_calls: NonNegativeInt = 0
    retries: NonNegativeInt
    total_requests: NonNegativeInt
    models: tuple[ModelUsage, ...]
    roles: tuple[RoleUsage, ...] | None = None


class BedrockTiming(Contract, frozen=True):
    """실행 중 각 전송 시도에서 관측한 시간의 합계. 한 대기 구간은 한 번만 센다."""

    shared_wait_ms: NonNegativeFloat
    retry_wait_ms: NonNegativeFloat
    queue_wait_ms: NonNegativeFloat
    sdk_response_ms: NonNegativeFloat


class BudgetAlert(Contract, frozen=True):
    """업무 종료 안내에는 계정·키 식별자나 팀 잔액을 포함하지 않는다."""

    scope: Literal["key", "user", "server"]
    status: Literal["warning", "exhausted", "insufficient"]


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
    budget_alerts: tuple[BudgetAlert, ...] = Field(default=(), exclude_if=lambda v: not v)
    failure: NonBlank | None = None
    failure_code: NonBlank | None = None
