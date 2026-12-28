"""위젯 연동 시험용 대역. 공용 앱에 기본 등록하지 않는다."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from app.contracts import Scope
from app.contracts.widget import (
    CreateItem,
    DeleteItem,
    EditItem,
    SetCompleted,
    WidgetAction,
    WidgetCandidate,
    WidgetData,
)


def _task(item_id: str, title: str, body: str) -> WidgetCandidate:
    return WidgetCandidate(
        id=item_id,
        kind="task",
        revision="1",
        title=title,
        body=body,
        completed=False,
        actions=("edit", "set_completed", "delete"),
    )


def example(scope: Scope) -> WidgetData:
    """hearts-client의 docs/examples/widgets.json과 같은 최초 화면."""
    return WidgetData(
        scope=scope,
        version=42,
        updated_at=datetime.fromisoformat("2030-04-12T09:41:00+09:00"),
        available={"schedule", "task", "work"},
        allow_create=True,
        candidates=(
            WidgetCandidate(
                id="meeting",
                kind="schedule",
                revision="1",
                title="기획 회의",
                starts_at=datetime.fromisoformat("2030-04-12T10:00:00+09:00"),
                body="다음 주 목표 정하기",
            ),
            _task("task_1", "안건 정리", "발표 순서와 시간을 확인하기"),
            _task("task_2", "자료 공유", "회의 자료를 정리해서 공유하기"),
            WidgetCandidate(
                id="notes",
                kind="work",
                revision="1",
                title="자료 정리",
                completed=True,
                subtitle="완료",
            ),
            WidgetCandidate(
                id="review",
                kind="work",
                revision="1",
                title="초안 검토",
                completed=False,
                subtitle="승인 대기",
            ),
        ),
    )


def _apply(data: WidgetData, action: WidgetAction) -> WidgetData:
    items = list(data.candidates)
    if isinstance(action, CreateItem):
        items.append(_task(uuid4().hex, action.value.title, action.value.body))
    else:
        index = next(i for i, item in enumerate(items) if item.id == action.target.id)
        item = items[index]
        if isinstance(action, DeleteItem):
            items.pop(index)
        else:
            fields = item.model_dump()
            fields["revision"] = str(data.version + 1)
            if isinstance(action, EditItem):
                fields.update(title=action.value.title, body=action.value.body, short=None)
            elif isinstance(action, SetCompleted):
                fields["completed"] = action.value
            items[index] = WidgetCandidate(**fields)
    return WidgetData(
        scope=data.scope,
        version=data.version + 1,
        updated_at=data.updated_at + timedelta(seconds=1),
        available=data.available,
        allow_create=data.allow_create,
        candidates=tuple(items),
    )


@dataclass
class _Transaction:
    data: WidgetData
    previous_digest: str | None

    async def commit(self, action: WidgetAction, digest: str) -> WidgetData:
        assert self.previous_digest is None
        self.data = _apply(self.data, action)
        self.previous_digest = digest
        return self.data


class MockWidgetProvider:
    def __init__(self, seed: Callable[[Scope], WidgetData] = example):
        self.seed = seed
        self._data: dict[Scope, WidgetData] = {}
        self._requests: dict[tuple[Scope, UUID], str] = {}
        self._changed = asyncio.Condition()

    async def read(self, scope: Scope) -> WidgetData:
        if scope not in self._data:
            self._data[scope] = self.seed(scope)
        return self._data[scope]

    @asynccontextmanager
    async def transaction(self, scope: Scope, request_id: UUID) -> AsyncIterator[_Transaction]:
        async with self._changed:
            current = await self.read(scope)
            key = (scope, request_id)
            tx = _Transaction(current, self._requests.get(key))
            yield tx
            if tx.data is not current:
                assert tx.previous_digest is not None
                self._requests[key] = tx.previous_digest
                self._data[scope] = tx.data
                self._changed.notify_all()

    async def wait_for_change(self, scope: Scope, after: int) -> None:
        async with self._changed:
            await self._changed.wait_for(lambda: self._data[scope].version > after)
