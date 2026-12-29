"""실제 위젯 조립·저장과 변경 전달. 네트워크와 외부 계정만 대체한다."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.contracts import Memory, Scope, TaskSource, TaskStatus, ToolResultField
from app.contracts.widget import (
    CollectionTarget,
    CreateItem,
    DeleteItem,
    EditItem,
    ItemTarget,
    WidgetConflict,
    WidgetDraft,
    WidgetNotFound,
    WidgetUnavailable,
)
from app.integration.widget_store import NAMESPACE, load_record, owner_key, save_record
from app.interaction.widget_provider import HeartsWidgets
from app.interaction.widgets import Widgets, collection, snapshot
from app.memory.store import MemoryStore
from app.runtime.checkpoint import memory_storage
from app.runtime.previews import RunPreviews

NOW = datetime(2030, 4, 12, 0, 30, tzinfo=UTC)


def owner():
    return Scope(user_id=uuid4(), assistant_id=uuid4())


def create(title):
    return CreateItem(
        request_id=uuid4(),
        target=CollectionTarget(kind="collection", id="today_open_tasks"),
        action="create",
        value=WidgetDraft(title=title, body=""),
    )


@asynccontextmanager
async def opened(storage, *, clock=lambda: NOW, runs=None, handler=None):
    def no_network(request):
        raise AssertionError("unexpected network")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler or no_network)) as http:
        provider = HeartsWidgets(storage, runs or {}, http, clock=clock)
        try:
            yield provider
        finally:
            await provider.close()
        assert not storage.widget_events


@pytest.mark.parametrize("database", [False, pytest.param(True, marks=pytest.mark.runtime_db)])
def test_tasks_reopen_replay_and_conflict(reopen, database):
    async def scenario():
        scope, other = owner(), owner()
        key = owner_key(scope)
        command = create("문서 검토")
        async with reopen() as storage, opened(storage) as provider:
            session = Widgets(provider, scope)
            first, retry = await asyncio.gather(
                session.change("today", command), session.change("today", command)
            )
            assert first == retry and first.version == 2
            data = await session.read()
            assert len(data.candidates) == 1
            task = data.candidates[0]
            target = ItemTarget(kind="item", id=task.id)
            before = await load_record(storage.store, scope, NOW)
            edit = EditItem(
                request_id=uuid4(),
                action="edit",
                target=target,
                expected_revision=task.revision,
                value=WidgetDraft(title=task.title, body="검토 기준"),
            )
            updated = await session.change("today", edit)
            assert updated.version == 3 and updated.widgets == first.widgets
            with pytest.raises(WidgetConflict):
                await save_record(storage.store, scope, before.model_copy(update={"version": 3}))

        async with reopen() as storage, opened(storage) as provider:
            session = Widgets(provider, scope)
            assert (await session.read()).candidates[0].body == "검토 기준"
            assert await session.change("today", command) == updated
            with pytest.raises(WidgetConflict):
                await session.change("today", edit.model_copy(update={"request_id": uuid4()}))
            with pytest.raises(WidgetNotFound):
                await Widgets(provider, other).change("today", edit)
            delete = DeleteItem(
                request_id=uuid4(), target=target, action="delete", expected_revision="2"
            )
            assert (await session.change("today", delete)).version == 4
            assert not (await session.read()).candidates
            row = await storage.store.aget(NAMESPACE, key)
            assert "검토 기준" not in str(row.value) and "문서 검토" not in str(row.value)
            await storage.store.adelete(NAMESPACE, key)
            await storage.store.adelete(NAMESPACE, owner_key(other))

    asyncio.run(scenario())


def test_active_personal_preferences_reorder_only_and_expire(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")

    async def scenario():
        scope, storage, now = owner(), memory_storage(), NOW
        memory = MemoryStore(storage.store, scope)
        async with opened(storage, clock=lambda: now) as provider:
            session = Widgets(provider, scope)
            for title in ("자료 정리", "운동 준비"):
                await session.change("today", create(title))
            start = await session.read()
            await memory.remember(
                uuid4(),
                [
                    Memory(text="자료 정리 우선", source="test", about_user=False),
                    Memory(
                        text="운동을 가장 중요하게 생각함",
                        source="test",
                        about_user=True,
                        expires_at=now + timedelta(minutes=1),
                    ),
                ],
            )
            storage.refresh_widgets(scope)
            await asyncio.wait_for(provider.wait_for_change(scope, start.version), timeout=2)
            ranked = await session.read()
            assert [item.title for item in ranked.candidates] == ["운동 준비", "자료 정리"]
            assert "중요하게" not in ranked.model_dump_json()
            assert provider.screens[scope].due == now + timedelta(minutes=1)
            now += timedelta(minutes=1)
            expired = await session.read()
            assert expired.candidates == start.candidates and expired.version > ranked.version
            await memory.remember(
                uuid4(), [Memory(text="운동 우선", source="test", about_user=True)]
            )
            storage.refresh_widgets(scope)
            assert (await session.read()).candidates == ranked.candidates
            await memory.forget((await memory.load()).keys())
            storage.refresh_widgets(scope)
            assert (await session.read()).candidates == start.candidates

    asyncio.run(scenario())


def summary_run(scope, **changes):
    run = SimpleNamespace(
        id=uuid4(),
        task=SimpleNamespace(scope=scope),
        accepted=True,
        result=None,
        mode="openai",
        expired=False,
        check_unavailable=False,
        events=[],
    )
    vars(run).update(changes)
    return run


def test_verified_work_and_pending_approval_are_distinct_from_plain_answers():
    async def scenario():
        storage, scope = memory_storage(), owner()
        pending = summary_run(
            scope,
            previews=RunPreviews(labels=["전화 발신"]),
            waiting=True,
            pending_question=None,
        )
        for label, outcome in [
            ("웹 검색", "succeeded"),
            ("전화 발신", "unknown"),
            ("가상 일정 조회", "succeeded"),
        ]:
            call = ToolResultField(call_index=1, label=label, value="원본 제외", outcome=outcome)
            await storage.activities.record(
                scope, TaskSource.USER, TaskStatus.COMPLETED, RunPreviews(calls={1: call}), None
            )
        await storage.activities.record(
            scope, TaskSource.USER, TaskStatus.COMPLETED, RunPreviews(), None
        )
        async with opened(
            storage, runs={pending.id: pending}, clock=lambda: datetime.now(UTC)
        ) as provider:
            data = await provider.read(scope)
            assert data.candidates[0].subtitle == "승인 대기"
            progress = snapshot(data).widgets[-1].components[0]
            assert (progress.value, progress.total) == (1, 3)
            assert "원본 제외" not in data.model_dump_json()
            assert not (await provider.read(owner())).candidates
            pending.result = True
            storage.refresh_widgets(scope)
            assert len((await provider.read(scope)).candidates) == 2

    asyncio.run(scenario())


def test_work_summary_checks_the_index_and_scope_before_reading_previews():
    async def scenario():
        scope = owner()
        # 차단할 실행에는 미리보기 자체를 두지 않는다.
        hidden = summary_run(scope)
        other = SimpleNamespace(
            task=SimpleNamespace(scope=scope.model_copy(update={"account_id": uuid4()}))
        )
        active = summary_run(scope, previews=RunPreviews(labels=["웹 검색"]), waiting=False)
        runs = {uuid4(): hidden, uuid4(): other, active.id: active}
        for excluded in ({"accepted": False}, {"mode": "mock"}, {"result": True}):
            run = summary_run(scope, **excluded)
            runs[run.id] = run
        async with opened(memory_storage(), runs=runs) as provider:
            data = await provider.read(scope)
            assert [item.id for item in data.candidates] == [f"run_{active.id.hex}"]

    asyncio.run(scenario())


def test_work_summary_skips_expired_and_unconfirmed_runs_until_rechecked():
    async def scenario():
        storage, scope = memory_storage(), owner()
        expired = summary_run(scope, expired=True)
        uncertain = summary_run(scope, check_unavailable=True)
        active = summary_run(scope, previews=RunPreviews(labels=["웹 검색"]), waiting=False)
        runs = {run.id: run for run in (expired, uncertain, active)}
        async with opened(storage, runs=runs) as provider:
            # 만료·상태 미확정 실행은 미리보기 없이도 정상 업무의 조회를 막지 않는다.
            data = await provider.read(scope)
            assert [item.id for item in data.candidates] == [f"run_{active.id.hex}"]

            uncertain.check_unavailable = False
            uncertain.previews = RunPreviews()
            uncertain.waiting = True
            uncertain.pending_question = "질문 원문 제외"
            storage.refresh_widgets(scope)
            refreshed = await provider.read(scope)
            assert {item.id: item.subtitle for item in refreshed.candidates} == {
                f"run_{active.id.hex}": "진행 중",
                f"run_{uncertain.id.hex}": "답변 대기",
            }
            assert "질문 원문 제외" not in refreshed.model_dump_json()

    asyncio.run(scenario())


def test_calendar_full_pages_cancellations_failure_and_disconnect():
    async def scenario():
        now, scope, storage = NOW, owner(), memory_storage()
        calls = []
        event = {
            "id": "private-id",
            "etag": "version",
            "summary": "수업",
            "status": "confirmed",
            "start": {"dateTime": "2030-04-12T09:32:00+09:00"},
            "end": {"dateTime": "2030-04-12T10:00:00+09:00"},
        }

        def handle(request):
            calls.append(request)
            assert request.url.host == "www.googleapis.com"
            assert request.headers["authorization"] == "Bearer test-only"
            assert "x-api-key" not in request.headers
            assert request.url.params["timeMin"] == "2030-04-12T00:00:00+09:00"
            if len(calls) == 1:
                return httpx.Response(200, json={"items": [], "nextPageToken": "next"})
            if len(calls) == 2:
                assert request.url.params["pageToken"] == "next"
                return httpx.Response(200, json={"items": [event]})
            if len(calls) == 3:
                return httpx.Response(200, json={"items": [{"status": "cancelled"}]})
            return httpx.Response(403, json={"detail": "private-error"})

        async with opened(storage, handler=handle, clock=lambda: now) as provider:
            first = await provider.calendar(scope, SecretStr("test-only"))
            assert first.candidates[0].starts_at and len(calls) == 2
            assert "private-id" not in first.model_dump_json()
            assert "schedule" not in (await provider.read(owner())).available
            now += timedelta(minutes=2)
            started = await provider.read(scope)
            assert started.version > first.version and not started.candidates[0].focus
            assert len(calls) == 2
            now += timedelta(minutes=3)
            cancelled = await provider.read(scope)
            assert collection(cancelled, "schedule").items == []
            assert len(calls) == 3
            now += timedelta(minutes=5)
            assert "schedule" not in (await provider.read(scope)).available
            assert provider.screens[scope].calendar is None
            with pytest.raises(WidgetUnavailable):
                await provider.calendar(scope, SecretStr("test-only"))
            stored = await storage.store.aget(NAMESPACE, owner_key(scope))
            for secret in ("private-id", "test-only", "수업", "private-error"):
                assert secret not in str(stored.value)

    asyncio.run(scenario())


def test_timer_refreshes_without_a_second_get_and_stops_after_close(monkeypatch):
    async def scenario():
        scope = owner()
        storage = memory_storage()
        calls = []
        now = datetime.now(UTC)
        event = {
            "id": "test",
            "etag": "one",
            "status": "confirmed",
            "summary": "변경 전",
            "start": {"dateTime": (now + timedelta(minutes=1)).isoformat()},
            "end": {"dateTime": (now + timedelta(hours=1)).isoformat()},
        }

        def respond(request):
            calls.append(request)
            return httpx.Response(200, json={"items": [event] if len(calls) == 1 else []})

        async with opened(storage, clock=lambda: datetime.now(UTC), handler=respond) as provider:
            before = await provider.calendar(scope, SecretStr("test-only"))
            worker = provider.screens[scope].worker
            await asyncio.wait_for(provider.wait_for_change(scope, before.version), timeout=3)
            after = await provider.read(scope)
            assert after.version > before.version and not after.candidates
            assert len(calls) >= 2
        assert worker.done() and not provider.screens

    monkeypatch.setattr(
        "app.integration.connectors.widget_calendar.INTERVAL", timedelta(seconds=0.2)
    )
    asyncio.run(scenario())


def test_calendar_expires_even_without_another_google_request():
    async def scenario():
        now, scope = NOW, owner()
        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(200, json={"items": []})

        async with opened(memory_storage(), handler=handle, clock=lambda: now) as provider:
            connected = await provider.calendar(scope, SecretStr("test-only"))
            assert "schedule" in connected.available
            now += timedelta(hours=1)
            assert "schedule" not in (await provider.read(scope)).available
            assert provider.screens[scope].calendar is None
            assert len(calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "status,reason",
    [
        (403, "rateLimitExceeded"),
        (403, "userRateLimitExceeded"),
        (403, "quotaExceeded"),
        (429, None),
    ],
)
def test_calendar_throttling_retries_without_reauthorization_or_partial_data(status, reason):
    async def scenario():
        now, scope, storage = NOW, owner(), memory_storage()
        all_day = {
            "id": "upstream-id",
            "etag": "upstream-rev",
            "status": "confirmed",
            "summary": "휴일",
            "location": "강당",
            "description": "세부 안내",
            "start": {"date": "2030-04-12"},
            "end": {"date": "2030-04-13"},
        }
        calls = []

        def google(request):
            calls.append(request)
            assert request.headers["authorization"] == "Bearer offline-test"
            fields = request.url.params["fields"]
            assert "description" in fields and "location" in fields and "attendees" not in fields
            assert "cookie" not in request.headers
            if len(calls) == 1:
                return httpx.Response(
                    200, json={"items": [all_day]}, headers={"set-cookie": "test=cookie"}
                )
            if len(calls) == 2:
                return httpx.Response(200, json={"items": [all_day], "nextPageToken": "unfinished"})
            if len(calls) in (3, 4):
                return httpx.Response(status, json={"error": {"errors": [{"reason": reason}]}})
            return httpx.Response(200, json={"items": [all_day | {"summary": "복구"}]})

        async with opened(storage, handler=google, clock=lambda: now) as provider:
            await Widgets(provider, scope).change("today", create("보고서"))
            original = await provider.calendar(scope, SecretStr("offline-test"))
            (holiday,) = [item for item in original.candidates if item.kind == "schedule"]
            assert holiday.subtitle == "종일" and holiday.starts_at is None
            assert holiday.body == "강당\n세부 안내"
            assert "upstream" not in original.model_dump_json()
            now += timedelta(minutes=5)
            limited = await provider.read(scope)
            assert limited.google_calendar == "unavailable"
            assert [item.title for item in limited.candidates] == ["보고서"]
            assert len(calls) == 3
            now += timedelta(minutes=5)
            assert (await provider.read(scope)).google_calendar == "unavailable"
            assert len(calls) == 4
            now += timedelta(minutes=5)
            assert (await provider.read(scope)).google_calendar == "unavailable"
            assert len(calls) == 4
            now += timedelta(minutes=5)
            recovered = await provider.read(scope)
            assert recovered.google_calendar == "connected"
            assert len(calls) == 5 and any(item.title == "복구" for item in recovered.candidates)
            assert original.version < limited.version < recovered.version
            assert (
                "offline-test"
                not in (await load_record(storage.store, scope, NOW)).model_dump_json()
            )

    asyncio.run(scenario())


def test_disconnect_forgets_access_even_if_storage_cannot_read(monkeypatch):
    async def scenario():
        now, scope, storage = NOW, owner(), memory_storage()
        calls = []

        def google(request):
            calls.append(request)
            return httpx.Response(200, json={"items": []})

        async def offline(*args, **kwargs):
            raise RuntimeError

        async with opened(storage, handler=google, clock=lambda: now) as provider:
            await provider.calendar(scope, SecretStr("offline-test"))
            with monkeypatch.context() as patch:
                patch.setattr("app.interaction.widget_provider.load_record", offline)
                with pytest.raises(WidgetUnavailable):
                    await provider.calendar(scope, None)
            screen = provider.screens[scope]
            assert screen.calendar is None and screen.data is None
            now += timedelta(minutes=6)
            assert (await provider.read(scope)).google_calendar == "expired"
            assert (await provider.calendar(scope, None)).google_calendar == "disconnected"
            assert len(calls) == 1

    asyncio.run(scenario())


def test_overnight_google_read_does_not_publish_previous_day():
    async def scenario():
        now = datetime.fromisoformat("2030-04-12T14:54:00+00:00")
        days = []

        def google(request):
            nonlocal now
            day = request.url.params["timeMin"][:10]
            days.append(day)
            if len(days) == 2:
                now += timedelta(minutes=2)
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "class",
                            "etag": "one",
                            "summary": day,
                            "status": "confirmed",
                            "start": {"dateTime": day + "T07:00:00+09:00"},
                            "end": {"dateTime": day + "T08:00:00+09:00"},
                        }
                    ]
                },
            )

        scope = owner()
        async with opened(memory_storage(), handler=google, clock=lambda: now) as provider:
            await provider.calendar(scope, SecretStr("offline-test"))
            now += timedelta(minutes=5)
            latest = await provider.read(scope)
            assert days == ["2030-04-12", "2030-04-12", "2030-04-13"]
            assert [item.title for item in latest.candidates] == ["2030-04-13"]

    asyncio.run(scenario())
