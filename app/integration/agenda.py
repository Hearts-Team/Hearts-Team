"""Hearts 개인 일정 원본. 기존 Runtime PostgreSQL에 항목별로 버전을 비교해 저장한다."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.types.json import Jsonb

from app.contracts import CalendarEvent, CalendarSnapshot, Scope, TimeWindow
from app.contracts.agenda import AgendaEntry, AgendaWrite
from app.contracts.operations import ResourceReadError
from app.core.worker import guard_commit
from app.integration.connectors.kat import normalize
from app.runtime.checkpoint import RuntimeStore

type Context = tuple[AgendaEntry, tuple[CalendarEvent, ...]]

# 한 SQL 스냅샷에서 원본과 관련 구간의 점유 일정만 읽는다.
_CONTEXT = (
    "SELECT key,value FROM store WHERE prefix=%(scope)s AND expires_at IS NULL "
    "AND (key=%(id)s OR (value->>'window' IS NOT NULL AND EXISTS ("
    " SELECT 1 FROM unnest(%(starts)s::timestamptz[],%(ends)s::timestamptz[]) AS w(lo,hi) "
    " WHERE (value#>>'{window,end}')::timestamptz > w.lo "
    " AND (value#>>'{window,start}')::timestamptz < w.hi))) "
    "ORDER BY (value#>>'{window,start}')::timestamptz,key"
)


class AgendaConflict(Exception):
    """다른 기기가 먼저 변경한 원본이다."""


def account_id(owner: Scope) -> UUID:
    return uuid5(owner.user_id, f"calendar:{owner.assistant_id}")


def as_event(item: AgendaEntry) -> CalendarEvent:
    if item.window is None:
        raise ValueError("마감은 시간을 차지하는 일정이 아닙니다.")
    return CalendarEvent(
        event_id=str(item.event_id),
        revision=str(item.revision),
        title=item.title,
        window=item.window,
    )


def _entry(row: dict) -> AgendaEntry:
    try:
        item = AgendaEntry.model_validate(row["value"])
        if str(item.event_id) != row["key"]:
            raise ValueError
        return item
    except (KeyError, ValueError):
        raise ResourceReadError("incomplete") from None


def _context_args(event_id: UUID, periods: tuple[TimeWindow, ...]) -> dict:
    return {
        "id": str(event_id),
        "starts": [period.start for period in periods],
        "ends": [period.end for period in periods],
    }


def _context(event_id: UUID, rows: list[dict]) -> Context:
    items = [_entry(row) for row in rows]
    primary = next((item for item in items if item.event_id == event_id), None)
    if primary is None:
        raise ResourceReadError("not_found")
    return primary, tuple(as_event(item) for item in items if item.window)


class Agenda:
    def __init__(self, store: RuntimeStore, owner: Scope):
        if not isinstance(store, RuntimeStore):
            raise ResourceReadError("unavailable")
        self.pool = store.conn
        self._transaction = None
        self.account = account_id(owner)
        if owner.account_id not in (None, self.account):
            raise ResourceReadError("not_found")
        self.prefix = f"calendar_v1.{owner.user_id}.{owner.assistant_id}"

    @classmethod
    @asynccontextmanager
    async def edit(cls, store: RuntimeStore, owner: Scope) -> AsyncGenerator["Agenda"]:
        """한 계정의 일정 조회, 변경, 결과 검증을 같은 연결에서 처리한다. 실패하면 모두 되돌린다."""
        agenda = cls(store, owner)
        async with agenda._locked() as db:
            agenda._transaction = db
            try:
                yield agenda
            finally:
                agenda._transaction = None

    @property
    def edit_connection(self) -> AsyncConnection:
        """일정과 함께 잠그는 원본도 edit의 트랜잭션에 참여한다."""
        if self._transaction is None:
            raise RuntimeError("Agenda.edit 안에서만 연결을 사용할 수 있습니다.")
        return self._transaction

    async def _rows(self, query: str, *, write: bool = False, **args):
        if self._transaction is not None:
            connection = nullcontext(self._transaction)
        else:
            connection = self._locked() if write else self.pool.connection()
        try:
            async with connection as db:
                result = await db.execute(query, {"scope": self.prefix, **args})
                return await result.fetchall()
        except (DatabaseError, TimeoutError):
            raise ResourceReadError("unavailable") from None

    @asynccontextmanager
    async def _locked(self):
        """겹침 검사와 저장 사이에 같은 소유자의 다른 쓰기가 끼어들지 못하게 한다."""
        try:
            async with self.pool.connection() as db, db.transaction(), guard_commit(db):
                await db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (self.prefix,)
                )
                yield db
        except (DatabaseError, TimeoutError):
            raise ResourceReadError("unavailable") from None

    async def get(self, event_id: UUID) -> AgendaEntry:
        rows = await self._rows(
            "SELECT key, value FROM store WHERE prefix=%(scope)s AND key=%(id)s AND expires_at IS NULL",
            id=str(event_id),
        )
        if not rows:
            raise ResourceReadError("not_found")
        return _entry(rows[0])

    async def put(self, event_id: UUID, body: AgendaWrite) -> AgendaEntry:
        values = body.model_dump(exclude={"expected_revision"})
        if body.inquiry:
            values["inquiry"]["phone_number"] = normalize(body.inquiry.phone_number)
        item = AgendaEntry(event_id=event_id, revision=uuid4(), **values)
        encoded = Jsonb(item.model_dump(mode="json"))
        if body.expected_revision is None:
            rows = await self._rows(
                "INSERT INTO store (prefix,key,value,ttl_minutes,expires_at) "
                "VALUES (%(scope)s,%(id)s,%(value)s,NULL,NULL) ON CONFLICT DO NOTHING RETURNING key,value",
                write=True,
                id=str(event_id),
                value=encoded,
            )
        else:
            rows = await self._rows(
                "UPDATE store SET value=%(value)s, updated_at=clock_timestamp() "
                "WHERE prefix=%(scope)s AND key=%(id)s AND expires_at IS NULL AND value->>'revision'=%(revision)s "
                "RETURNING key,value",
                write=True,
                id=str(event_id),
                value=encoded,
                revision=str(body.expected_revision),
            )
        if rows:
            return _entry(rows[0])
        # 응답이 끊긴 직후 같은 PUT을 다시 보내도 새 버전이 생기지 않는다.
        try:
            saved = await self.get(event_id)
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
        else:
            if saved.model_copy(update={"revision": item.revision}) == item:
                return saved
        raise AgendaConflict

    async def delete(self, event_id: UUID, revision: UUID) -> None:
        # 늦게 온 생성 재전송으로 지운 정보가 되살아나지 않게 ID만 남긴다.
        rows = await self._rows(
            "UPDATE store SET value='{}'::jsonb, updated_at=clock_timestamp(), "
            "ttl_minutes=1440, expires_at=clock_timestamp()+interval '1 day' "
            "WHERE prefix=%(scope)s AND key=%(id)s AND expires_at IS NULL AND value->>'revision'=%(revision)s "
            "RETURNING key",
            write=True,
            id=str(event_id),
            revision=str(revision),
        )
        if not rows:
            await self.get(event_id)
            raise AgendaConflict

    async def book(
        self,
        source_id: UUID,
        source_revision: UUID,
        window: TimeWindow,
        *,
        event_id: UUID,
        revision: UUID,
    ) -> None:
        """확정된 예약을 반영한다. 원본 일정은 시간만 옮기고, 마감은 두고 새 일정을 더한다.

        revision은 이 변경의 고정 ID다. 응답을 잃은 뒤 같은 요청을 다시 보내도 한 번만 반영된다.
        """
        move = event_id == source_id
        async with self._locked() as db:
            result = await db.execute(
                "SELECT key,value FROM store WHERE prefix=%(scope)s AND expires_at IS NULL "
                "AND key=ANY(%(ids)s)",
                {"scope": self.prefix, "ids": [str(source_id), str(event_id)]},
            )
            items = {item.event_id: item for item in map(_entry, await result.fetchall())}
            saved = items.get(event_id)
            if saved and saved.revision == revision and saved.window == window:
                return
            source = items.get(source_id)
            if (
                source is None
                or source.revision != source_revision
                or move != (source.window is not None)
                or (source.deadline and window.end > source.deadline)
            ):
                raise AgendaConflict
            result = await db.execute(
                "SELECT 1 FROM store WHERE prefix=%(scope)s AND expires_at IS NULL "
                "AND key<>%(id)s AND (value#>>'{window,end}')::timestamptz > %(start)s "
                "AND (value#>>'{window,start}')::timestamptz < %(end)s LIMIT 1",
                {
                    "scope": self.prefix,
                    "id": str(source_id),
                    "start": window.start,
                    "end": window.end,
                },
            )
            if await result.fetchone():
                raise AgendaConflict
            item = (
                source.model_copy(update={"window": window, "revision": revision})
                if move
                else AgendaEntry(
                    event_id=event_id, revision=revision, title=source.title, window=window
                )
            )
            # 원본 버전은 잠금 안에서 확인했다. 지운 일정의 ID가 남아 있으면 되살리지 않는다.
            query = (
                "UPDATE store SET value=%(value)s, updated_at=clock_timestamp() "
                "WHERE prefix=%(scope)s AND key=%(id)s AND expires_at IS NULL RETURNING key"
                if move
                else "INSERT INTO store (prefix,key,value,ttl_minutes,expires_at) "
                "VALUES (%(scope)s,%(id)s,%(value)s,NULL,NULL) ON CONFLICT DO NOTHING RETURNING key"
            )
            result = await db.execute(
                query,
                {
                    "scope": self.prefix,
                    "id": str(event_id),
                    "value": Jsonb(item.model_dump(mode="json")),
                },
            )
            if not await result.fetchone():
                raise AgendaConflict

    async def entries(
        self, period: TimeWindow | None = None, *, after: datetime | None = None
    ) -> list[AgendaEntry]:
        query = (
            "SELECT key,value FROM store WHERE prefix=%(scope)s AND expires_at IS NULL "
            "AND ((value#>>'{window,end}')::timestamptz > %(start)s "
            "AND (value#>>'{window,start}')::timestamptz < %(end)s "
            "OR (value->>'deadline')::timestamptz >= %(start)s "
            "AND (value->>'deadline')::timestamptz < %(end)s) "
            "ORDER BY coalesce(value#>>'{window,start}',value->>'deadline')::timestamptz,key"
        )
        if period:
            rows = await self._rows(query, start=period.start, end=period.end)
        elif after:
            rows = await self._rows(
                "SELECT key,value FROM store WHERE prefix=%(scope)s AND expires_at IS NULL "
                "AND coalesce(value#>>'{window,start}',value->>'deadline')::timestamptz > %(after)s",
                after=after,
            )
        else:
            raise ValueError("조회 구간이 필요합니다.")
        return [_entry(row) for row in rows]

    async def snapshot(self, period: TimeWindow) -> CalendarSnapshot:
        items = await self.entries(period)
        return CalendarSnapshot(
            account_id=self.account,
            period=period,
            synced_at=datetime.now(UTC),
            events=tuple(as_event(item) for item in items if item.window),
        )

    async def context(self, event_id: UUID, periods: tuple[TimeWindow, ...]) -> Context:
        return _context(event_id, await self._rows(_CONTEXT, **_context_args(event_id, periods)))

    @asynccontextmanager
    async def locked_context(
        self, event_id: UUID, periods: tuple[TimeWindow, ...]
    ) -> AsyncGenerator[Context]:
        """블록이 끝날 때까지 같은 소유자의 일정 쓰기를 모두 기다리게 한다.

        블록에서는 짧은 로컬 작업만 한다. 같은 연결 풀을 다시 쓰면 잠금을 기다리는 쓰기와
        서로 막히고, 오래 걸리면 기다리던 쓰기가 DB 제한 시간을 넘겨 실패한다.
        """
        async with self._locked() as db:
            result = await db.execute(
                _CONTEXT, {"scope": self.prefix, **_context_args(event_id, periods)}
            )
            yield _context(event_id, await result.fetchall())
