"""기존 승인 도구가 장부에서 읽은 예약만 본인 일정으로 저장하는지 검증한다."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from app.contracts import Action, Task, TimeWindow, ToolOutcome
from app.contracts.agenda import AgendaEntry, AgendaWrite
from app.contracts.interfaces import ActionConflict
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda
from app.integration.notice_times import SEOUL
from app.integration.venues import NAMESPACE, Book, FixtureRequest
from app.runtime.checkpoint import memory_storage
from app.runtime.steps import validate_arguments
from app.runtime.venue_agenda import agenda_spec
from app.runtime.venue_tools import VenueTools

from .run_helpers import blocked_after_wait, new_scope

NOW = datetime(2031, 5, 1, 8, tzinfo=SEOUL)
START = NOW + timedelta(days=2, hours=2)
WINDOW = TimeWindow(start=START, end=START + timedelta(hours=8))


class Calendar:
    """Agenda.edit와 같이 성공한 변경 전체만 노출한다."""

    def __init__(self):
        self.original = AgendaEntry(
            event_id=uuid4(), revision=uuid4(), title="동호회 모임", window=WINDOW
        )
        self.items = {self.original.event_id: self.original}
        self.inserts = 0
        self.lose_reply = False

    @asynccontextmanager
    async def edit(self, store, scope):
        self.pending = self.items.copy()
        yield self
        self.items = self.pending
        if self.lose_reply:
            self.lose_reply = False
            raise ResourceReadError("unavailable")

    async def get(self, key):
        if key not in self.pending:
            raise ResourceReadError("not_found")
        return self.pending[key]

    async def put(self, key, body):
        assert key not in self.pending and body.expected_revision is None
        self.inserts += 1
        entry = AgendaEntry(
            event_id=key, revision=uuid4(), **body.model_dump(exclude={"expected_revision"})
        )
        self.pending[key] = entry
        return entry


@pytest.fixture
def calendar(monkeypatch):
    calendar = Calendar()
    monkeypatch.setattr(Agenda, "edit", staticmethod(calendar.edit))
    return calendar


def now():
    return NOW


def active():
    return False


async def setup(storage, task, original, stopped=active):
    book = Book(storage, task.scope)
    view = await book.seed(FixtureRequest(request_id=uuid4()), NOW)
    venues = VenueTools(round_id=view.round_id)
    ref = venues.bind(original)
    source = venues.events[ref]
    for merchant in ("studio", "yeoul"):
        ledger = await book.read()
        offers = ledger.offers(source, original, NOW, 3, 60)
        offer = next(o for o in offers if o.slot.merchant_id == merchant)
        await book.reserve(offer, uuid4(), now, active, run_id=uuid4(), mode="openai")
    venues.confirmed[ref] = (await book.read()).rows(source)
    spec = agenda_spec(venues, book, task, now, stopped)
    return venues, spec, ref


def request():
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal="Hearts에 추가해 줘.")


def action_for(task, spec, ref, rows):
    args = {"event_ref": ref, "reservation_ids": [str(r.reservation_id) for r in rows]}
    checked = validate_arguments(spec.tool, args).model_dump(mode="json")
    assert checked == args
    return Action(
        operation_id=uuid4(),
        task_id=task.task_id,
        scope=task.scope,
        tool_name=spec.tool.name,
        arguments=spec.prepare(checked),
    )


async def invoke(spec, action):
    return await spec.tool.ainvoke({**action.arguments, "action": action})


@pytest.mark.parametrize("cause", ["expired", "revoked", "stopped"])
@pytest.mark.parametrize("destination", ["ledger", "calendar"])
def test_venue_write_rechecks_after_waiting_for_original(calendar, monkeypatch, cause, destination):
    async def scenario():
        storage, task = memory_storage(), request()
        book = Book(storage, task.scope)
        if destination == "calendar":
            venues, spec, ref = await setup(storage, task, calendar.original)
            action = action_for(task, spec, ref, venues.confirmed[ref])
        else:
            view = await book.seed(FixtureRequest(request_id=uuid4()), NOW)
            venues = VenueTools(round_id=view.round_id)
            ref = venues.bind(calendar.original)
            source = venues.events[ref]
            offer = (await book.read()).offers(source, calendar.original, NOW, 3, 60)[0]
            slot = str(offer.slot_id)
            venues.offers[slot] = offer
            tools = venues.specs(book, task, uuid4(), "openai", now, active, None, None)
            spec = next(s for s in tools if s.tool.name == "reserve_venue")
            action = Action(
                operation_id=uuid4(),
                task_id=task.task_id,
                scope=task.scope,
                tool_name=spec.tool.name,
                arguments={"slot_id": slot, "offer": offer.model_dump(mode="json")},
            )
        before = await book.read()
        get = calendar.get

        async def delayed(key):
            item = await get(key)
            interrupt()
            return item

        with blocked_after_wait(monkeypatch, action, cause) as interrupt:
            monkeypatch.setattr(calendar, "get", delayed)
            await invoke(spec, action)
        assert calendar.inserts == 0
        assert await book.read() == before

    asyncio.run(scenario())


def test_hearts_schedule_approval_is_separate_and_recovers_without_duplicates(calendar):
    async def scenario():
        task = request()
        venues, spec, ref = await setup(memory_storage(), task, calendar.original)
        assert spec.needs_approval and spec.retry_on_unknown is False
        assert set(spec.tool.tool_call_schema.model_fields) == {"event_ref", "reservation_ids"}
        rows = venues.confirmed[ref]
        action = action_for(task, spec, ref, rows)
        preview = spec.build_preview(action)
        assert "Hearts" in preview.title and "알림" in preview.notice
        for field, row in zip(preview.fields, rows, strict=True):
            assert row.merchant in field.value and row.location in field.value
            assert f"{row.starts_at:%H:%M}~{row.ends_at:%H:%M}" in field.value
        assert (await spec.recover(action)).outcome == ToolOutcome.UNKNOWN
        assert calendar.inserts == 0
        calendar.lose_reply = True
        assert (await invoke(spec, action)).outcome == ToolOutcome.UNKNOWN
        recovered = await spec.recover(action)
        assert recovered.operation_id == action.operation_id
        assert recovered.outcome == ToolOutcome.SUCCEEDED
        assert recovered.data["device_calendar"] is recovered.data["reminder"] is False
        assert len(recovered.data["entries"]) == 2
        again = action_for(task, spec, ref, rows)
        assert (await invoke(spec, again)).data == recovered.data
        assert calendar.items[calendar.original.event_id] == calendar.original
        assert len(calendar.items) == 3 and calendar.inserts == 2

    asyncio.run(scenario())


def test_hearts_schedule_rejects_unverified_ids_and_changed_approval(calendar):
    async def scenario():
        task = request()
        venues, spec, ref = await setup(memory_storage(), task, calendar.original)
        rows = venues.confirmed[ref]
        with pytest.raises(ValueError):
            action_for(task, spec, ref, rows[:1] * 2)
        with pytest.raises(ValueError):
            action_for(task, spec, "other", rows)
        action = action_for(task, spec, ref, rows)
        with pytest.raises(ActionConflict):
            await invoke(spec, action.model_copy(update={"scope": new_scope()}))
        with pytest.raises(ActionConflict):
            await spec.tool.ainvoke(
                {**action.arguments, "reservation_ids": [rows[1].reservation_id], "action": action}
            )
        venues.confirmed.clear()
        with pytest.raises(ValueError):
            action_for(task, spec, ref, rows)
        with pytest.raises(ActionConflict):
            await spec.recover(action)
        assert calendar.inserts == 0

    asyncio.run(scenario())


def test_hearts_schedule_rolls_back_on_stop_and_preserves_edited_entries(calendar):
    async def scenario():
        task = request()
        storage = memory_storage()
        venues, stopping, ref = await setup(
            storage, task, calendar.original, stopped=lambda: calendar.inserts > 0
        )
        rows = venues.confirmed[ref]
        action = action_for(task, stopping, ref, rows)
        assert (await invoke(stopping, action)).outcome == ToolOutcome.FAILED
        assert calendar.items == {calendar.original.event_id: calendar.original}

        spec = agenda_spec(venues, Book(storage, task.scope), task, now, active)
        one = action_for(task, spec, ref, rows[:1])
        assert (await invoke(spec, one)).outcome == ToolOutcome.SUCCEEDED
        partial = await spec.recover(action)
        assert partial.outcome == ToolOutcome.PARTIAL and len(partial.data["entries"]) == 1
        assert len(calendar.items) == 2
        key = next(k for k in calendar.items if k != calendar.original.event_id)
        edited = calendar.items[key].model_copy(update={"title": "내가 바꾼 제목"})
        calendar.items[key] = edited
        assert (await invoke(spec, action_for(task, spec, ref, rows))).outcome == ToolOutcome.FAILED
        assert calendar.items[key] == edited and len(calendar.items) == 2
        calendar.items[calendar.original.event_id] = calendar.original.model_copy(
            update={"revision": uuid4()}
        )
        other = action_for(task, spec, ref, rows[1:])
        assert (await invoke(spec, other)).outcome == ToolOutcome.FAILED
        assert calendar.items[key] == edited and len(calendar.items) == 2

    asyncio.run(scenario())


@pytest.mark.runtime_db
def test_hearts_schedule_reopens_and_verifies_postgres_without_touching_the_original(
    reopen, monkeypatch
):
    def guard_pool(pool):
        # 장부 작업이 별도 비동기 작업에서 연결을 빌려도 일정 잠금과 겹치면 실패한다.
        borrow = pool.connection
        held = asyncio.Lock()

        @asynccontextmanager
        async def connection(*args, **kwargs):
            assert not held.locked(), "일정 트랜잭션에서 풀 연결을 다시 요청했습니다."
            async with held, borrow(*args, **kwargs) as db:
                yield db

        monkeypatch.setattr(pool, "connection", connection)

    async def scenario():
        task = request()
        async with reopen() as storage:
            agenda = Agenda(storage.store, task.scope)
            guard_pool(agenda.pool)
            original = await agenda.put(uuid4(), AgendaWrite(title="동호회 모임", window=WINDOW))
            venues, spec, ref = await setup(storage, task, original)
            rows = venues.confirmed[ref]
            action = action_for(task, spec, ref, rows)
            assert (await invoke(spec, action)).outcome == ToolOutcome.SUCCEEDED
        async with reopen() as storage:
            agenda = Agenda(storage.store, task.scope)
            guard_pool(agenda.pool)
            book = Book(storage, task.scope)
            spec = agenda_spec(venues, book, task, now, active)
            assert (await spec.recover(action)).outcome == ToolOutcome.SUCCEEDED
            async with agenda.pool.connection() as db:
                result = await db.execute(
                    "SELECT ttl_minutes, expires_at - updated_at AS lifetime "
                    "FROM store WHERE prefix=%s AND key=%s",
                    (NAMESPACE[0], book.key),
                )
                assert await result.fetchone() == {
                    "ttl_minutes": 1440,
                    "lifetime": timedelta(days=1),
                }
            entries = await agenda.entries(WINDOW)
            assert len(entries) == 3 and original in entries
            for row in rows:
                (entry,) = [e for e in entries if row.merchant in e.title]
                assert entry.window == TimeWindow(start=row.starts_at, end=row.ends_at)
                assert row.location in entry.title

    asyncio.run(scenario())
