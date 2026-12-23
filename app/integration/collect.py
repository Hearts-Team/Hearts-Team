"""외부 서비스에서 새로 생긴 변화만 가져와 Event로 바꾼다. 출처와 상관없이 같은 규칙을 쓴다."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import JsonValue

from app.contracts import Event, Scope


@dataclass(frozen=True)
class Change:
    """출처 어댑터가 돌려주는 변화 하나. 같은 변화는 다시 읽어도 같은 값이어야 한다."""

    event_type: str
    resource_id: str
    revision: str
    occurred_at: datetime
    payload: dict[str, JsonValue]


class Source(Protocol):
    """Gmail, YouTube 같은 출처마다 하나씩 만든다."""

    name: str

    def changes_since(self, cursor: str | None) -> tuple[Sequence[Change], str]:
        """cursor 이후의 변화와 다음 cursor를 돌려준다. None이면 지금부터 수집을 시작한다."""
        ...


def event_id(scope: Scope, source: str, change: Change) -> UUID:
    """같은 계정, 출처, 변화에는 항상 같은 ID를 만든다. 받는 쪽은 이 ID로 중복을 거른다."""
    key = "/".join(
        [
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id),
            source,
            change.event_type,
            change.resource_id,
            change.revision,
        ]
    )
    return uuid5(NAMESPACE_URL, f"hearts:event:{key}")


def collect(source: Source, scope: Scope, cursor: str | None) -> tuple[list[Event], str]:
    """cursor 이후의 새 Event와 다음 cursor를 돌려준다.

    cursor 저장은 호출하는 쪽이 한다. 저장에 실패해 같은 cursor로 다시 불러도
    같은 변화에는 같은 event_id가 나온다.
    """
    changes, next_cursor = source.changes_since(cursor)
    events = [
        Event(
            event_id=event_id(scope, source.name, change),
            scope=scope,
            source=source.name,
            event_type=change.event_type,
            resource_id=change.resource_id,
            revision=change.revision,
            occurred_at=change.occurred_at,
            payload=change.payload,
        )
        for change in changes
    ]
    return events, next_cursor
