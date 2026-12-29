"""위젯의 후보 선택, 재전송 및 실행과 독립적인 변경 구독."""

import asyncio
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.contracts import Scope
from app.contracts.widget import (
    DeleteItem,
    EditItem,
    ItemTarget,
    WidgetConflict,
    WidgetData,
    WidgetDraft,
    WidgetNotFound,
    WidgetUnavailable,
)
from app.interaction import router
from app.interaction.widgets import Widgets, collection, detail, snapshot
from mocks.widgets import MockWidgetProvider, example


def owner():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


def edit(body):
    return EditItem(
        request_id=uuid4(),
        target=ItemTarget(kind="item", id="task_1"),
        expected_revision="1",
        action="edit",
        value=WidgetDraft(title="안건 정리", body=body),
    )


def test_unknown_source_is_different_from_an_empty_writable_list():
    data = example(owner())
    empty = WidgetData(
        scope=data.scope, version=0, updated_at=data.updated_at, available=set(), candidates=()
    )
    assert snapshot(empty).widgets == []
    with pytest.raises(WidgetNotFound):
        collection(empty, "today_open_tasks")
    connected = WidgetData(**{**empty.model_dump(), "available": {"task"}, "allow_create": True})
    group = collection(connected, "today_open_tasks")
    assert group.actions == ("create",) and group.items == []
    assert snapshot(connected).widgets[0].components[0].value == 0


def test_focus_order_is_independent_of_complete_lists_and_verified_work_count():
    data = example(owner())
    meeting, first, second, done, pending = data.candidates
    data = data.model_copy(update={"candidates": (second, meeting, first, done, pending)})
    focus, day, work = snapshot(data).widgets
    assert [part.target.id for part in focus.components] == [
        "task_2",
        "meeting",
        "today_open_tasks",
    ]
    assert day.components[3].value == len(collection(data, "today_open_tasks").items) == 2
    progress = work.components[0]
    assert (progress.value, progress.total) == (1, 2)
    assert detail(data, "meeting").due_at == meeting.starts_at
    assert not hasattr(collection(data, "schedule").items[0], "body")


def test_completed_schedule_counts_but_completed_task_does_not():
    data = example(owner())
    meeting, first, second, *_ = data.candidates
    candidates = (
        meeting.model_copy(update={"completed": True}),
        first.model_copy(update={"completed": True}),
        second,
    )
    focus, day = snapshot(data.model_copy(update={"candidates": candidates})).widgets
    task, group = focus.components
    assert task.type == "item" and group.type == "count"
    assert (task.target.id, group.target.id) == ("task_2", "today_open_tasks")
    schedules, tasks = day.components[1], day.components[3]
    assert schedules.type == "count" and tasks.type == "count"
    assert (schedules.value, tasks.value) == (1, 1)


def test_reject_unavailable_sources_duplicates_and_ambiguous_versions():
    data = example(owner()).model_dump()
    for patch in (
        {"available": {"task"}},
        {"candidates": data["candidates"] * 2},
        {"version": 2**53},
        {"updated_at": "2030-04-12T09:41:00"},
    ):
        with pytest.raises(ValidationError):
            WidgetData.model_validate(data | patch)


def test_wrong_provider_scope_cannot_be_read_or_changed():
    async def run():
        other = example(owner())
        session = Widgets(MockWidgetProvider(lambda scope: other), owner())
        with pytest.raises(WidgetNotFound):
            await session.read()
        with pytest.raises(WidgetNotFound):
            await session.change("next", edit("초안"))

    asyncio.run(run())


def test_long_body_cannot_be_offered_for_edit_and_large_lists_are_not_truncated():
    data = example(owner())
    task = data.candidates[1]
    with pytest.raises(ValidationError):
        type(task).model_validate(task.model_dump() | {"body": "가" * 4001})
    rows = tuple(
        task.model_copy(update={"id": f"row_{i}", "title": "가" * 500}) for i in range(700)
    )
    with pytest.raises(WidgetUnavailable):
        collection(data.model_copy(update={"candidates": rows}), "today_open_tasks")


def test_concurrent_edits_use_the_revision_and_replayed_deletes_do_not_write_twice():
    async def run():
        session = Widgets(MockWidgetProvider(), owner())
        results = await asyncio.gather(
            session.change("next", edit("내용 A")),
            session.change("today", edit("내용 B")),
            return_exceptions=True,
        )
        assert sum(isinstance(result, WidgetConflict) for result in results) == 1
        data = await session.read()
        assert data.version == 43
        delete = DeleteItem(
            request_id=uuid4(),
            target=ItemTarget(kind="item", id="task_1"),
            expected_revision=detail(data, "task_1").revision,
            action="delete",
        )
        deleted, retry = await asyncio.gather(*(session.change("next", delete) for _ in range(2)))
        assert deleted == retry and retry.version == 44
        with pytest.raises(WidgetNotFound):
            detail(await session.read(), "task_1")

    asyncio.run(run())


def test_stream_catches_up_after_read_and_emits_only_own_version(monkeypatch):
    async def run():
        provider = MockWidgetProvider()
        session, other = Widgets(provider, owner()), Widgets(provider, owner())
        stream = (await router.widget_events(session)).body_iterator
        assert await anext(stream) == 'event: widgets_changed\ndata: {"version":42}\n\n'
        # 소비자가 다음 이벤트를 요청하기 전에 저장된 변경도 놓치지 않는다.
        await other.change("next", edit("다른 사용자"))
        assert await anext(stream) == ": ping\n\n"
        before = snapshot(await session.read())
        after = await session.change("next", edit("본문만 변경"))
        assert before.widgets == after.widgets
        assert await anext(stream) == 'event: widgets_changed\ndata: {"version":43}\n\n'
        await stream.aclose()
        reconnect = (await router.widget_events(session)).body_iterator
        assert await anext(reconnect) == 'event: widgets_changed\ndata: {"version":43}\n\n'
        await reconnect.aclose()

    monkeypatch.setattr(router, "PING_SECONDS", 0.05)
    asyncio.run(run())
