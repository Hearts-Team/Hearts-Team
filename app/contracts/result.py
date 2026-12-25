"""도구 호출 결과와 업무 전체의 처리 결과."""

from enum import StrEnum
from uuid import UUID

from pydantic import Field, JsonValue

from ._base import Contract


class ToolOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ToolResult(Contract):
    operation_id: UUID
    outcome: ToolOutcome
    data: dict[str, JsonValue] = Field(default_factory=dict)
    error: str | None = None


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_CLARIFICATION = "waiting_clarification"
    VERIFYING = "verifying"
    VERIFICATION_PENDING = "verification_pending"
    COMPLETED = "completed"
    PARTIAL_FAILED = "partial_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskResult(Contract):
    task_id: UUID
    status: TaskStatus
    message: str
