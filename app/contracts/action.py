"""한 업무에서 수행할 개별 도구 호출."""

from uuid import UUID

from pydantic import JsonValue

from ._base import Contract, NonBlank
from .task import Scope


class Action(Contract, frozen=True):
    """같은 외부 변경을 재확인할 때는 operation_id를 유지한다."""

    operation_id: UUID
    task_id: UUID
    scope: Scope
    tool_name: NonBlank
    arguments: dict[str, JsonValue]
    expected_revision: NonBlank | None = None
