"""원본 출처와 변경 시각을 포함한 외부 이벤트."""

from uuid import UUID

from pydantic import AwareDatetime, JsonValue

from ._base import Contract, NonBlank
from .task import Scope


class Event(Contract):
    event_id: UUID
    scope: Scope
    source: NonBlank
    event_type: NonBlank
    resource_id: NonBlank
    revision: NonBlank
    occurred_at: AwareDatetime
    payload: dict[str, JsonValue]
