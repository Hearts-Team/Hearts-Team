"""개인 API 소유자마다 최신 위젯 한 벌을 준비하고 바뀐 경우에만 구독을 깨운다."""

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr

from app.contracts import Scope, TimeWindow
from app.contracts.agenda import AgendaEntry
from app.contracts.operations import ResourceReadError
from app.contracts.widget import (
    WidgetAction,
    WidgetCandidate,
    WidgetConflict,
    WidgetData,
    WidgetPreferences,
    WidgetUnavailable,
)
from app.integration.agenda import Agenda
from app.integration.connectors.google_calendar import ListedEvent, list_primary_events
from app.integration.connectors.widget_calendar import INTERVAL, CalendarSession
from app.integration.widget_store import WidgetRecord, load_record, save_record
from app.memory import conversation
from app.memory.store import MemoryStore
from app.proactivity.widget_priority import IMMINENT, ordered
from app.runtime.checkpoint import RuntimeStore, Storage
from app.runtime.widget_work import work_items

if TYPE_CHECKING:
    from app.runtime.runs import Run

SEOUL = ZoneInfo("Asia/Seoul")
logger = logging.getLogger(__name__)


def _appointment(entry: AgendaEntry, now: datetime, zone: ZoneInfo) -> WidgetCandidate:
    if entry.window:
        start = entry.window.start.astimezone(zone)
        end = entry.window.end.astimezone(zone)
        label = f"{start:%H:%M}–{end:%H:%M}"
        if start.date() != end.date():
            label = f"{start:%m/%d %H:%M}–{end:%m/%d %H:%M}"
    else:
        start = entry.deadline.astimezone(zone)
        label = f"{start:%H:%M} 마감"
    return WidgetCandidate(
        id=f"calendar_{entry.event_id.hex}",
        kind="schedule",
        revision=str(entry.revision),
        title=entry.title,
        short=entry.title if len(entry.title) <= 32 else entry.title[:31] + "…",
        subtitle=label,
        body=label,
        starts_at=start if start > now else None,
        due_at=start,
        focus=start > now,
    )


@dataclass
class _Screen:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    refresh: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    calendar: CalendarSession | None = None
    data: WidgetData | None = None
    published: int = -1
    due: datetime | None = None
    worker: asyncio.Task | None = None
    active_until: float = 0
    timer: asyncio.TimerHandle | None = None

    def schedule(self, due: datetime, now: datetime) -> None:
        if self.timer:
            self.timer.cancel()
        self.due = due
        self.timer = asyncio.get_running_loop().call_later(
            max(0.1, (due - now).total_seconds()), self.refresh.set
        )


@dataclass
class _Write:
    data: WidgetData
    previous_digest: str | None
    record: WidgetRecord
    provider: "HeartsWidgets"
    screen: _Screen

    async def commit(self, action: WidgetAction, digest: str) -> WidgetData:
        if self.previous_digest is not None:
            raise WidgetConflict
        async with self.provider._source():
            updated = self.record.apply(action, digest)
            # 저장 응답이 끊기더라도 다음 조회에서 DB를 다시 확인한다.
            self.screen.data = None
            return await self.provider._build(self.data.scope, self.screen, updated)


class HeartsWidgets:
    def __init__(
        self,
        storage: Storage,
        runs: dict[UUID, "Run"],
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        extra_work: Callable[[Scope], Awaitable[WidgetCandidate | None]] | None = None,
    ):
        self.storage = storage
        self.runs = runs
        self.http = http
        self.clock = clock
        self.extra_work = extra_work
        self.screens: dict[Scope, _Screen] = {}
        storage.calendar_readers.append(self.google_events)

    async def close(self) -> None:
        self.storage.calendar_readers.remove(self.google_events)
        workers = []
        for scope, screen in self.screens.items():
            self.storage.widget_events.pop(scope, None)
            if screen.timer:
                screen.timer.cancel()
            if screen.worker:
                screen.worker.cancel()
                workers.append(screen.worker)
        await asyncio.gather(*workers, return_exceptions=True)
        self.screens.clear()

    async def stop_for_deletion(self, scope: Scope) -> None:
        screen = self.screens.pop(scope, None)
        self.storage.widget_events.pop(scope, None)
        if screen and screen.timer:
            screen.timer.cancel()
        if screen and screen.worker:
            screen.worker.cancel()
            await asyncio.gather(screen.worker, return_exceptions=True)

    def _screen(self, scope: Scope) -> _Screen:
        screen = self.screens.get(scope)
        if screen is None:
            screen = self.screens[scope] = _Screen()
            self.storage.widget_events[scope] = screen.refresh
            screen.worker = asyncio.create_task(self._watch(scope, screen))
        screen.active_until = asyncio.get_running_loop().time() + 600
        return screen

    async def _watch(self, scope: Scope, screen: _Screen) -> None:
        # 연결된 캘린더는 앱이 닫혀도 권한이 살아 있는 동안 정기 수집한다.
        loop = asyncio.get_running_loop()
        while True:
            wait = screen.active_until - loop.time()
            if screen.calendar:
                wait = max(wait, (screen.calendar.expires_at - self.clock()).total_seconds())
            if wait <= 0 and not screen.lock.locked():
                if screen.timer:
                    screen.timer.cancel()
                self.storage.widget_events.pop(scope, None)
                self.screens.pop(scope, None)
                return
            try:
                async with asyncio.timeout(max(0.1, wait)):
                    await screen.refresh.wait()
            except TimeoutError:
                continue
            try:
                async with screen.lock:
                    if not self._stale(screen):
                        continue
                    async with self._source():
                        await self._refresh(scope, screen)
            except (WidgetUnavailable, WidgetConflict):
                # 원본 오류 내용을 전송하거나 빈 목록을 저장하지 않는다.
                screen.data = None
                now = self.clock()
                screen.schedule(now + timedelta(seconds=15), now)
                screen.refresh.clear()

    def _stale(self, screen: _Screen) -> bool:
        return screen.refresh.is_set() or screen.due is None or screen.due <= self.clock()

    @asynccontextmanager
    async def _source(self):
        try:
            yield
        except (WidgetUnavailable, WidgetConflict):
            raise
        except Exception as exc:
            logger.warning("위젯 저장소 확인 실패 (%s)", type(exc).__name__)
            raise WidgetUnavailable from None

    async def _refresh(self, scope: Scope, screen: _Screen) -> WidgetData:
        screen.refresh.clear()
        screen.data = None
        if screen.calendar and self.clock() >= screen.calendar.expires_at:
            screen.calendar = None
        record = await load_record(self.storage.store, scope, self.clock())
        return await self._build(scope, screen, record)

    async def _build(self, scope: Scope, screen: _Screen, record: WidgetRecord) -> WidgetData:
        now = self.clock()
        zone = ZoneInfo(record.preferences.timezone) if record.preferences.timezone else SEOUL
        calendar = screen.calendar
        if calendar and calendar.zone.key != zone.key:
            # 달력 날짜 경계가 달라지면 기존 캐시를 쓰지 않는다. 토큰 만료 시각은 유지한다.
            screen.calendar = calendar = CalendarSession(calendar.access, zone, calendar.expires_at)
        if calendar and now < calendar.expires_at:
            try:
                await calendar.refresh(self.http, now)
                updated = self.clock()
                if (
                    updated < calendar.expires_at
                    and calendar.day != updated.astimezone(zone).date()
                ):
                    # 조회 중 자정을 넘겼다면 어제 Google 목록과 오늘의 DB 일정을 섞지 않는다.
                    await calendar.refresh(self.http, updated)
            except WidgetUnavailable:
                pass  # 일정을 확인하지 못해도 Hearts 할 일과 업무는 계속 쓸 수 있다.
        now = self.clock()
        if calendar and now >= calendar.expires_at:
            screen.calendar = calendar = None
        local = now.astimezone(zone)
        midnight = datetime.combine(local.date() + timedelta(days=1), time.min, zone)
        deadlines = [now + INTERVAL, midnight]
        available = {"task", "work"}
        items = [task.candidate() for task in record.tasks]
        if isinstance(self.storage.store, RuntimeStore):
            today = TimeWindow(start=datetime.combine(local.date(), time.min, zone), end=midnight)
            entries = await Agenda(self.storage.store, scope).entries(today)
            available.add("schedule")
            for entry in entries:
                candidate = _appointment(entry, now, zone)
                items.append(candidate)
                deadlines.extend([candidate.due_at - IMMINENT, candidate.due_at])
        google_status = "expired" if record.google_linked else "disconnected"
        if calendar:
            google_status = "connected" if calendar.events is not None else "unavailable"
            deadlines.extend([calendar.next_read, calendar.expires_at])
            if calendar.events is not None:
                available.add("schedule")
                for event in calendar.events:
                    items.append(event.candidate(now))
                    deadlines.extend([event.start - IMMINENT, event.start])
        if self.extra_work and (extra := await self.extra_work(scope)):
            items.append(extra)
            deadlines.append(extra.due_at)
        items.extend(await work_items(self.storage.activities, self.runs, scope, local))
        memories = []
        if conversation.enabled():
            try:
                active = await MemoryStore(self.storage.store, scope).load_active(at=now)
                memories = list(active.values())
                deadlines.extend(m.expires_at for m in memories if m.expires_at and m.about_user)
            except Exception as exc:
                logger.warning("위젯 선호 조회 생략 (%s)", type(exc).__name__)
        data = WidgetData(
            scope=scope,
            version=record.version,
            updated_at=record.updated_at,
            available=available,
            google_calendar=google_status,
            candidates=ordered(items, memories, now, preferred=record.preferences.topics),
            allow_create=True,
        )
        # 집합의 순서는 프로세스마다 달라질 수 있다.
        content = data.model_dump_json(exclude={"version", "updated_at", "scope", "available"})
        fingerprint = hashlib.sha256((",".join(sorted(available)) + content).encode()).hexdigest()
        if record.fingerprint != fingerprint:
            data = data.model_copy(update={"version": record.version + 1, "updated_at": now})
            await save_record(
                self.storage.store,
                scope,
                record.model_copy(
                    update={"version": data.version, "updated_at": now, "fingerprint": fingerprint}
                ),
            )
        screen.schedule(min(when for when in deadlines if when and when > now), self.clock())
        if screen.published != data.version:
            screen.published = data.version
            screen.changed.set()
            screen.changed = asyncio.Event()
        screen.data = data
        return data

    async def google_events(
        self, scope: Scope, period: TimeWindow
    ) -> tuple[ListedEvent, ...] | None:
        """본인이 채팅에서 물은 기간의 제목과 시각만 읽는다. 결과는 위젯에 보관하지 않는다.

        연결한 적이 없으면 None이다. 연결했지만 읽지 못하면 빈 일정과 구분해 ResourceReadError를 낸다.
        """
        screen = self.screens.get(scope)
        calendar = screen.calendar if screen else None
        if calendar is None or self.clock() >= calendar.expires_at:
            try:
                async with self._source():
                    record = await load_record(self.storage.store, scope, self.clock())
            except WidgetUnavailable:
                raise ResourceReadError("unavailable") from None
            if record.google_linked:
                raise ResourceReadError("revoked")
            return None
        try:
            async with asyncio.timeout(8):
                return await list_primary_events(
                    self.http, calendar.access.get_secret_value(), period, calendar.zone
                )
        except TimeoutError:
            raise ResourceReadError("unavailable") from None

    async def read(self, scope: Scope) -> WidgetData:
        screen = self._screen(scope)
        async with screen.lock, self._source():
            if screen.data is None or self._stale(screen):
                return await self._refresh(scope, screen)
            return screen.data

    @asynccontextmanager
    async def transaction(self, scope: Scope, request_id: UUID) -> AsyncIterator[_Write]:
        screen = self._screen(scope)
        async with screen.lock:
            async with self._source():
                data = await self._refresh(scope, screen)
                record = await load_record(self.storage.store, scope, self.clock())
                if record.version != data.version:
                    raise WidgetConflict
            yield _Write(data, record.receipts.get(request_id), record, self, screen)

    async def wait_for_change(self, scope: Scope, after: int) -> None:
        screen = self._screen(scope)
        while screen.published <= after:
            await screen.changed.wait()

    async def preferences(
        self, scope: Scope, body: WidgetPreferences | None = None
    ) -> WidgetPreferences:
        screen = self._screen(scope)
        async with screen.lock, self._source():
            record = await load_record(self.storage.store, scope, self.clock())
            current = record.preferences
            if body is None:
                return current
            topics = tuple(word.strip() for word in body.topics)
            # 기존 앱이 선호어만 수정해도 저장해 둔 시간대를 지우지 않는다.
            zone = body.timezone if "timezone" in body.model_fields_set else current.timezone
            if topics == current.topics and zone == current.timezone:
                return current
            if body.revision != current.revision:
                raise WidgetConflict
            updated = WidgetPreferences(revision=current.revision + 1, topics=topics, timezone=zone)
            screen.data = None
            # 화면 순서가 같아도 다른 기기에서 변경을 감지해야 한다.
            await self._build(
                scope, screen, record.model_copy(update={"preferences": updated, "fingerprint": ""})
            )
            return updated

    async def calendar(
        self, scope: Scope, access: SecretStr | None, zone: ZoneInfo | None = None
    ) -> WidgetData:
        screen = self._screen(scope)
        async with screen.lock, self._source():
            if access is None:
                # DB가 일시 중단돼도 사용자가 해제한 연결로 다시 조회하지 않는다.
                screen.calendar = None
                screen.data = None
            record = await load_record(self.storage.store, scope, self.clock())
            if access is not None:
                now = self.clock()
                current = record.preferences
                if zone is None:
                    zone = ZoneInfo(current.timezone) if current.timezone else SEOUL
                elif zone.key != current.timezone:
                    updated = WidgetPreferences(
                        revision=current.revision + 1, topics=current.topics, timezone=zone.key
                    )
                    record = record.model_copy(update={"preferences": updated, "fingerprint": ""})
                calendar = CalendarSession(access, zone, now + timedelta(hours=1))
                await calendar.refresh(self.http, now)
                screen.calendar = calendar
            screen.data = None
            try:
                return await self._build(
                    scope, screen, record.model_copy(update={"google_linked": access is not None})
                )
            except BaseException:
                # 연결 저장이 불확실하면 새 토큰과 예전 토큰 모두 폐기한다.
                screen.calendar = None
                raise
