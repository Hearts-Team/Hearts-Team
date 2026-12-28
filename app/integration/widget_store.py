"""Hearts 할 일과 사용자별 화면 버전. 외부 일정·실행·기억의 원문은 저장하지 않는다."""

from datetime import datetime
from uuid import UUID, uuid4

from langgraph.store.memory import InMemoryStore
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, Field

from app.contracts import Scope
from app.contracts._base import Contract
from app.contracts.widget import (
    CreateItem,
    DeleteItem,
    EditItem,
    WidgetAction,
    WidgetCandidate,
    WidgetConflict,
    WidgetDraft,
    WidgetPreferences,
    WidgetUnavailable,
    WidgetVersion,
)
from app.runtime.checkpoint import RuntimeStore

NAMESPACE = ("widget_v1",)


def owner_key(scope: Scope) -> str:
    return f"{scope.user_id}:{scope.assistant_id}:{scope.account_id or 'none'}"


class Todo(WidgetDraft):
    id: UUID = Field(default_factory=uuid4)
    revision: int = 1
    completed: bool = False

    def candidate(self) -> WidgetCandidate:
        return WidgetCandidate(
            id=f"task_{self.id.hex}",
            kind="task",
            revision=str(self.revision),
            title=self.title,
            short=self.title if len(self.title) <= 32 else self.title[:31] + "…",
            body=self.body,
            completed=self.completed,
            actions=("edit", "set_completed", "delete"),
        )


class WidgetRecord(Contract, frozen=True):
    version: WidgetVersion = 0
    updated_at: AwareDatetime
    fingerprint: str = ""
    tasks: tuple[Todo, ...] = ()
    preferences: WidgetPreferences = WidgetPreferences(revision=0, topics=())
    google_linked: bool = False
    receipts: dict[UUID, str] = Field(default_factory=dict)

    def apply(self, action: WidgetAction, digest: str) -> "WidgetRecord":
        tasks = list(self.tasks)
        if isinstance(action, CreateItem):
            tasks.append(Todo(title=action.value.title, body=action.value.body))
        else:
            for index, task in enumerate(tasks):
                if action.target.id == f"task_{task.id.hex}":
                    break
            else:
                raise WidgetConflict
            if str(task.revision) != action.expected_revision:
                raise WidgetConflict
            if isinstance(action, DeleteItem):
                tasks.pop(index)
            else:
                changes = (
                    action.value.model_dump()
                    if isinstance(action, EditItem)
                    else {"completed": action.value}
                )
                tasks[index] = task.model_copy(update={**changes, "revision": task.revision + 1})
        return self.model_copy(
            update={"tasks": tuple(tasks), "receipts": {**self.receipts, action.request_id: digest}}
        )


async def load_record(
    store: RuntimeStore | InMemoryStore, scope: Scope, now: datetime
) -> WidgetRecord:
    row = await store.aget(NAMESPACE, owner_key(scope), refresh_ttl=False)
    if row is None:
        return WidgetRecord(updated_at=now)
    return WidgetRecord.model_validate(row.value)


async def save_record(
    store: RuntimeStore | InMemoryStore, scope: Scope, record: WidgetRecord
) -> None:
    """본문·접수 비교값·화면 버전을 한 행에 쓴다. 늦게 끝난 수집은 새 변경을 덮지 못한다."""
    key = owner_key(scope)
    value = record.model_dump(mode="json")
    if isinstance(store, InMemoryStore):
        row = store.get(NAMESPACE, key)
        if (row.value["version"] if row else 0) != record.version - 1:
            raise WidgetConflict
        store.put(NAMESPACE, key, value, index=False)
        saved = store.get(NAMESPACE, key).value
    else:
        async with store.conn.connection() as conn:
            if record.version == 1:
                result = await conn.execute(
                    "INSERT INTO store (prefix, key, value, ttl_minutes, expires_at) "
                    "VALUES (%s, %s, %s, NULL, NULL) ON CONFLICT DO NOTHING RETURNING value",
                    (NAMESPACE[0], key, Jsonb(value)),
                )
            else:
                result = await conn.execute(
                    "UPDATE store SET value=%s, updated_at=clock_timestamp() "
                    "WHERE prefix=%s AND key=%s AND value->>'version'=%s RETURNING value",
                    (Jsonb(value), NAMESPACE[0], key, str(record.version - 1)),
                )
            row = await result.fetchone()
            if row is None:
                raise WidgetConflict
            saved = row["value"]
    if saved != value:
        raise WidgetUnavailable
