"""사용자 요청과 선제 제안에서 시작하는 업무."""

from enum import StrEnum
from uuid import UUID

from pydantic import Field

from ._base import Contract, NonBlank


class Scope(Contract, frozen=True):
    """서버가 확인한 사용자와 비서. 계정 선택 전에는 account_id가 없다."""

    user_id: UUID
    assistant_id: UUID
    account_id: UUID | None = None


class TaskSource(StrEnum):
    USER = "user"
    PROACTIVE = "proactive"
    SCHEDULED = "scheduled"


class Task(Contract):
    task_id: UUID
    scope: Scope
    source: TaskSource
    goal: NonBlank
    constraints: list[NonBlank] = Field(default_factory=list)
