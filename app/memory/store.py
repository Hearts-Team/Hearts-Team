"""사용자별 기억 저장소. 실행 상태와 같은 LangGraph store를 쓰되 보관 기간을 두지 않는다."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Collection, Iterable
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from typing import NamedTuple, Self
from uuid import UUID, uuid4, uuid5
from weakref import WeakValueDictionary

from langgraph.store.base import BaseStore, GetOp, PutOp
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg import AsyncConnection
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb, set_json_loads
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, model_validator
from pydantic_core import from_json

from app.contracts import Memory, Scope

# 저장소는 개수 제한 없이 읽는 방법을 제공하지 않는다.
NO_LIMIT = 2**31 - 1
CONSENT_KEY = "sensitive"
# 민감정보는 저장 키로 구분한다. Memory에 필드를 더하면 이전 버전이 그 사용자의 기억을 모두 읽지 못한다.
SENSITIVE = "sensitive:"
# 처리 중인 요청의 표시. 처리를 마친 표시와 해시가 다르고, 처리를 마치면 지운다.
STARTED = ":start"
FORGETTING = ":forget"
_load_memory_json = partial(from_json, cache_strings=False)
BeforeWrite = Callable[[], Awaitable[None]]


class SensitiveConsent(BaseModel):
    """본인의 민감정보를 기억해도 되는지에 대한 선택. decided_at이 없으면 아직 고르지 않았다."""

    agreed: bool = Field(default=False, strict=True)
    decided_at: AwareDatetime | None = None
    # 철회한 뒤 다시 한 동의를 이전 동의와 구별한다. 시각은 같거나 되돌아갈 수 있다.
    decision_id: UUID | None = None

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if self.agreed and (self.decided_at is None or self.decision_id is None):
            raise ValueError("동의한 시각과 ID가 필요합니다.")
        return self


def _decide(saved: dict | None, agreed: bool, at: datetime) -> SensitiveConsent:
    """이미 한 동의는 그대로 둔다. 읽을 수 없는 기록은 동의로 보지 않는다."""
    try:
        previous = SensitiveConsent.model_validate(saved or {})
    except ValidationError:
        previous = SensitiveConsent()
    if agreed and previous.agreed:
        return previous
    return SensitiveConsent(agreed=agreed, decided_at=at, decision_id=uuid4())


def is_active(memory: Memory, at: datetime) -> bool:
    """만료 시각이 되는 순간부터 쓰지 않는다."""
    end = memory.expires_at
    if end is None:
        return True
    # 같은 tzinfo끼리는 Python이 시계가 뒤로 간 뒤의 두 번째 시각(fold)을 구별하지 않는다.
    if at.tzinfo is end.tzinfo:
        at = at.astimezone(UTC)
    return at < end


# 잘못된 기간을 PostgreSQL이 자정이나 다음 날로 바꾸지 않도록 먼저 형식을 검사한다.
_VALID_END = """value->>'expires_at' ~
    '^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]'
    '([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?'
    '([Zz]|[+-][0-9]{2}:[0-5][0-9])$'
    AND pg_input_is_valid(value->>'expires_at', 'timestamptz')"""


async def delete_expired_memories(conn: AsyncConnection) -> int:
    """모든 Scope에서 만료된 기억을 100건씩 최대 10묶음 지우고 건수를 반환한다."""
    # 기억은 store.expires_at이 비어 있다. 잘못된 값이나 시간대 없는 날짜는 지우지 않는다.
    # 묶음마다 앞쪽의 유효한 기억을 다시 검사하지 않도록 기본 키 순서로 이어 간다.
    after = ("memories.", "")
    removed = 0
    async with conn.cursor(row_factory=tuple_row) as cursor:
        for _ in range(10):
            await cursor.execute(
                f"""
                WITH expired AS (
                    SELECT ctid FROM store
                    WHERE prefix LIKE 'memories.%%' AND (prefix, key) > (%s, %s)
                      AND value->>'expires_at' IS NOT NULL
                      AND prefix ~ '^memories[.][^.]+[.][^.]+[.][^.]+$'
                      AND CASE WHEN {_VALID_END}
                          THEN (value->>'expires_at')::timestamptz <= now() END
                    ORDER BY prefix, key LIMIT 100 FOR UPDATE SKIP LOCKED
                ), deleted AS (
                    DELETE FROM store USING expired WHERE store.ctid = expired.ctid
                    RETURNING prefix, key
                )
                SELECT prefix, key, count(*) OVER () FROM deleted
                ORDER BY prefix DESC, key DESC LIMIT 1
                """,
                after,
            )
            row = await cursor.fetchone()
            if not row:
                break
            prefix, key, count = row
            removed += count
            if count < 100:
                break
            after = (prefix, key)
    return removed


def _forgotten(namespace: tuple[str, ...]) -> tuple[str, ...]:
    return ("forgotten", *namespace[1:])


def _marker_key(key: str) -> str:
    # 원래 키에 민감정보 표시가 있으므로 개별 삭제 이력에는 해시만 남긴다.
    return hashlib.sha256(key.encode()).hexdigest()


async def _mark_forgotten(conn: AsyncConnection, marker: str, key: str) -> None:
    await conn.execute(
        "INSERT INTO store (prefix, key, value) VALUES (%s, %s, '{}'::jsonb) "
        "ON CONFLICT DO NOTHING",
        (marker, _marker_key(key)),
    )


async def _lock_key(conn: AsyncConnection, prefix: str, key: str) -> None:
    # 행이 없을 때도 삭제와 저장을 같은 순서로 처리한다. 대기 뒤 새 문장에서 표시를 확인한다.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (prefix + ":" + key,)
    )


def memory_key(run_id: UUID, text: str, *, sensitive: bool = False) -> str:
    """같은 실행의 같은 말은 항상 같은 키다."""
    return f"{SENSITIVE if sensitive else ''}{uuid5(run_id, text)}"


def _request_key(request_id: UUID, stage: str = "") -> str:
    return _marker_key(f"{request_id}{stage}")


class Receipt(NamedTuple):
    """같은 요청을 전에 받았는지. 실행 기록이 사라져도 남는다."""

    done: bool
    # 지우기 시작했다. 다시 받아도 지울 기억을 새로 고르지 않는다.
    forgot: bool
    # 처음 받은 시각
    said_at: datetime


class Saved(NamedTuple):
    count: int
    # 동의가 유효하지 않아 저장하지 않은 민감정보의 건수
    refused: int


class ConsentRequired(Exception):
    """본인의 민감정보인데 지금 유효한 동의가 없다."""


class AlreadyForgotten(Exception):
    """이 실행의 이 말은 다른 실행에서 이미 지웠다."""


class MemoryPostgresStore(AsyncPostgresStore):
    """일반 항목은 LangGraph에 맡기고 기억의 쓰기와 삭제만 같은 키별로 직렬화한다."""

    atomic_memory_writes = True

    async def aput(self, namespace, key, value, *args, **kwargs):
        if len(namespace) != 4 or namespace[0] != "memories":
            return await super().aput(namespace, key, value, *args, **kwargs)
        await self._write_memory(namespace, key, value)

    async def adelete(self, namespace, key):
        if len(namespace) != 4 or namespace[0] != "memories":
            return await super().adelete(namespace, key)
        await self._write_memory(namespace, key, None)

    async def put_memory(
        self,
        conn: AsyncConnection,
        namespace,
        key: str,
        value: dict,
        said_at: datetime | None = None,
    ) -> bool:
        """열린 트랜잭션에서 한 건을 쓴다. 키를 먼저 잠가야 하며, 이미 잊은 말이면 쓰지 않는다."""
        written = await conn.execute(
            # 한 트랜잭션의 now()는 모두 같다. 말한 순서대로 읽도록 문장마다 다른 시각을 남긴다.
            "INSERT INTO store (prefix, key, value, created_at, updated_at) "
            "SELECT %s, %s, %s, COALESCE(%s::timestamptz, clock_timestamp()), clock_timestamp() "
            "WHERE NOT EXISTS "
            "(SELECT 1 FROM store WHERE prefix=%s AND key=%s) "
            "ON CONFLICT (prefix, key) DO UPDATE SET value=EXCLUDED.value, "
            "updated_at=EXCLUDED.updated_at, ttl_minutes=NULL, expires_at=NULL",
            (
                ".".join(namespace),
                key,
                Jsonb(value),
                said_at,
                ".".join(_forgotten(namespace)),
                _marker_key(key),
            ),
        )
        return written.rowcount == 1

    async def _write_memory(self, namespace, key, value):
        prefix = ".".join(namespace)
        marker = ".".join(_forgotten(namespace))
        async with self.conn.connection() as conn, conn.transaction():
            await _lock_key(conn, prefix, key)
            if value is None:
                await _mark_forgotten(conn, marker, key)
                await conn.execute("DELETE FROM store WHERE prefix=%s AND key=%s", (prefix, key))
                return
            if not await self.put_memory(conn, namespace, key, value):
                raise AlreadyForgotten


# 메모리 저장소에서는 같은 이벤트 루프에서 실행 중인 작업끼리만 잠금을 공유한다.
_locks = WeakValueDictionary()


class MemoryStore:
    def __init__(self, store: BaseStore, scope: Scope):
        self.store = store
        # 사용자, 비서, 계정이 모두 같은 기억만 읽고 쓴다.
        owner = (
            str(scope.user_id),
            str(scope.assistant_id),
            str(scope.account_id or "none"),
        )
        self.namespace = ("memories", *owner)
        self.consent_namespace = ("memory_consent", *owner)
        self.received_namespace = ("received", *owner)

    def _guard(self, key: str):
        if getattr(self.store, "atomic_memory_writes", False):
            return nullcontext()
        return _locks.setdefault((self.store, self.namespace, key), asyncio.Lock())

    async def _read(self, *, at: datetime | None = None, keys: Collection[str] | None = None):
        # 한 목록에 서로 다른 시점의 행을 섞지 않는다. 삭제 표시는 동일한 스냅샷에서 제외한다.
        pool = getattr(self.store, "conn", None)
        marker = _forgotten(self.namespace)
        if pool is not None:
            query = (
                "SELECT m.key, m.value, m.updated_at FROM store m WHERE m.prefix=%s "
                "AND (m.expires_at IS NULL OR m.expires_at > now()) "
                "AND NOT EXISTS (SELECT 1 FROM store d WHERE d.prefix=%s "
                "AND d.key=encode(sha256(convert_to(m.key, 'UTF8')), 'hex')) "
            )
            args = [".".join(self.namespace), ".".join(marker)]
            if keys is not None:
                query += "AND m.key = ANY(%s) "
                args.append(list(keys))
            if at is not None:
                # 유효 기간을 해석할 수 없는 행은 임의로 버리지 않고 일반 검증을 거친다.
                query += f"AND CASE WHEN {_VALID_END} THEN (value->>'expires_at')::timestamptz > %s ELSE true END "
                args.append(at)
            if keys is None:
                # 한 메시지의 기억은 created_at이 같다. 저장한 순서가 말한 순서다.
                query += "ORDER BY created_at, updated_at"
            async with (
                pool.connection() as conn,
                conn.cursor(row_factory=tuple_row, binary=True) as cursor,
            ):
                # 기억의 문자열이 캐시에 남지 않도록 이 조회 커서에만 디코더를 지정한다.
                set_json_loads(_load_memory_json, context=cursor)
                await cursor.execute(query, args)
                return await cursor.fetchall()

        if keys is None:
            # asearch는 하위 경로까지 돌려준다. 같은 키여도 다른 범위면 읽지 않는다.
            items = await self.store.asearch(self.namespace, limit=NO_LIMIT)
            items = sorted(
                (i for i in items if i.namespace == self.namespace),
                key=lambda i: (i.created_at, i.updated_at),
            )
        else:
            found = await self.store.abatch([GetOp(self.namespace, k, False) for k in keys])
            items = [item for item in found if item is not None]
        if not items:
            return []
        markers = await self.store.abatch([GetOp(marker, _marker_key(i.key), False) for i in items])
        return [
            (item.key, item.value, item.updated_at)
            for item, deleted in zip(items, markers, strict=True)
            if deleted is None
        ]

    async def load(self) -> dict[str, Memory]:
        """저장한 순서대로 기억을 반환한다. 만료된 기억도 있으므로 모델에 보내지 않는다."""
        return {k: Memory.model_validate(value) for k, value, _ in await self._read()}

    async def load_active(
        self,
        *,
        at: datetime,
        versions: dict[str, str] | None = None,
        keys: Collection[str] | None = None,
    ) -> dict[str, Memory]:
        """한 시점의 글과 수정 시각을 함께 읽는다. 유효 기간과 Scope는 항상 검사한다."""
        if at.utcoffset() is None:
            raise ValueError("조회 시각에는 시간대가 필요합니다.")
        active = {}
        for key, value, updated in await self._read(at=at, keys=keys):
            memory = Memory.model_validate(value)
            if is_active(memory, at):
                active[key] = memory
                if versions is not None:
                    stamp = updated.astimezone(UTC).isoformat()
                    versions[key] = hashlib.sha256(
                        f"{stamp}:{memory.model_dump_json()}".encode()
                    ).hexdigest()
        return active

    async def consent(self) -> SensitiveConsent:
        item = await self.store.aget(self.consent_namespace, CONSENT_KEY)
        return SensitiveConsent.model_validate(item.value) if item else SensitiveConsent()

    async def decide_consent(self, agreed: bool, *, at: datetime) -> SensitiveConsent:
        """선택을 저장한다. 동의하지 않으면 저장된 민감정보도 함께 지우며, 실패하면 둘 다 바뀌지 않는다."""
        pool = getattr(self.store, "conn", None)
        if pool is None:
            # 메모리 저장소의 동기 호출 사이에는 다른 작업이 끼어들지 않는다.
            saved = self.store.get(self.consent_namespace, CONSENT_KEY)
            decided = _decide(saved and saved.value, agreed, at)
            value = decided.model_dump(mode="json")
            self.store.put(self.consent_namespace, CONSENT_KEY, value, index=False)
            if not agreed:
                for item in self.store.search(self.namespace, limit=NO_LIMIT):
                    if item.namespace == self.namespace and item.key.startswith(SENSITIVE):
                        self.store.delete(self.namespace, item.key)
            return decided
        async with pool.connection() as conn, conn.transaction():
            # 첫 선택에는 잠글 행이 없으므로 먼저 만든다. 동시에 온 다른 첫 선택은 여기서 기다린다.
            await conn.execute(
                "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s) "
                "ON CONFLICT (prefix, key) DO NOTHING",
                (
                    ".".join(self.consent_namespace),
                    CONSENT_KEY,
                    Jsonb(SensitiveConsent().model_dump(mode="json")),
                ),
            )
            rows = await conn.execute(
                "SELECT value FROM store WHERE prefix = %s AND key = %s FOR UPDATE",
                (".".join(self.consent_namespace), CONSENT_KEY),
            )
            row = await rows.fetchone()
            decided = _decide(row and row["value"], agreed, at)
            value = decided.model_dump(mode="json")
            # 이 행을 잠근 채 지운다. 진행 중인 저장은 먼저 끝나 함께 지워지거나, 끝난 뒤의 선택을 본다.
            await conn.execute(
                "UPDATE store SET value = %s, updated_at = now() WHERE prefix = %s AND key = %s",
                (Jsonb(value), ".".join(self.consent_namespace), CONSENT_KEY),
            )
            if not agreed:
                await conn.execute(
                    "DELETE FROM store WHERE prefix = %s AND starts_with(key, %s)",
                    (".".join(self.namespace), SENSITIVE),
                )
        return decided

    async def receive(self, request_id: UUID, said_at: datetime) -> Receipt:
        """처음 받은 요청이면 받은 시각을 남긴다. 처리에 실패해 다시 받아도 그 시각을 쓴다."""
        done, started, forgetting = (
            _request_key(request_id, stage) for stage in ("", STARTED, FORGETTING)
        )
        pool = getattr(self.store, "conn", None)
        if pool is None:
            found = {
                key: item.created_at
                for key in (done, started, forgetting)
                if (item := self.store.get(self.received_namespace, key))
            }
            if not found:
                self.store.put(self.received_namespace, started, {}, index=False)
                self.store.get(self.received_namespace, started).created_at = said_at
        else:
            prefix = ".".join(self.received_namespace)
            async with pool.connection() as conn, conn.transaction():
                await conn.execute(
                    "INSERT INTO store (prefix, key, value, created_at) "
                    "SELECT %s, %s, '{}'::jsonb, %s "
                    "WHERE NOT EXISTS (SELECT 1 FROM store WHERE prefix=%s AND key=%s) "
                    "ON CONFLICT DO NOTHING",
                    (prefix, started, said_at, prefix, done),
                )
                rows = await conn.execute(
                    "SELECT key, created_at FROM store WHERE prefix=%s AND key = ANY(%s)",
                    (prefix, [done, started, forgetting]),
                )
                found = {row["key"]: row["created_at"] for row in await rows.fetchall()}
        return Receipt(
            done in found, forgetting in found, found.get(done) or found.get(started) or said_at
        )

    async def start_forgetting(self, request_id: UUID) -> None:
        key = _request_key(request_id, FORGETTING)
        await self.store.aput(self.received_namespace, key, {}, index=False, ttl=None)

    async def remember(
        self,
        run_id: UUID,
        memories: Iterable[Memory],
        sensitive: Iterable[Memory] = (),
        consent: SensitiveConsent | None = None,
        request_id: UUID | None = None,
        said_at: datetime | None = None,
        *,
        before_write: BeforeWrite | None = None,
    ) -> Saved:
        """한 메시지의 기억을 모두 저장하거나 하나도 저장하지 않는다.

        같은 실행의 같은 말은 한 번만 저장한다. 이미 지운 말은 뺀다. sensitive는 consent가 지금도
        유효한 동의일 때만 저장한다. 철회한 뒤 다시 동의했으면 다른 동의다.
        request_id를 주면 처리 중 표시를 마친 표시로 함께 바꾼다. said_at은 요청을 받은 시각이다. 늦게
        저장해도 그사이 고쳐 말한 내용보다 앞에 오도록 저장한 시각 대신 이 시각으로 정렬한다.
        """
        said_at = said_at or datetime.now(UTC)
        sensitive = list(sensitive)
        rows = {memory_key(run_id, m.text): m.model_dump(mode="json") for m in memories}
        private = {
            memory_key(run_id, m.text, sensitive=True): m.model_dump(mode="json")
            for m in (sensitive if consent and consent.agreed else ())
        }
        expected = consent.model_dump(mode="json") if private else None
        refused = len(sensitive)
        pool = getattr(self.store, "conn", None)
        if pool is None:
            if before_write:
                await before_write()
            # 메모리 저장소는 확인부터 저장까지 다른 작업에 양보하지 않는다.
            if private:
                chosen = self.store.get(self.consent_namespace, CONSENT_KEY)
                if chosen and chosen.value == expected:
                    rows |= private
                    refused = 0
            marker = _forgotten(self.namespace)
            puts = [
                PutOp(self.namespace, key, value, False)
                for key, value in rows.items()
                if self.store.get(marker, _marker_key(key)) is None
            ]
            saved = len(puts)
            if request_id:
                puts.append(PutOp(self.received_namespace, _request_key(request_id), {}, False))
            dated = list(puts)
            if request_id:
                puts += [
                    PutOp(self.received_namespace, _request_key(request_id, stage), None)
                    for stage in (STARTED, FORGETTING)
                ]
            await self.store.abatch(puts)
            for put in dated:
                # 메모리 저장소는 저장한 시각만 남기므로 저장한 항목의 시각을 바꾼다.
                self.store.get(put.namespace, put.key).created_at = said_at
            return Saved(saved, refused)
        async with pool.connection() as conn, conn.transaction():
            # 같은 말을 동시에 저장하는 요청끼리 서로 기다리지 않도록 같은 순서로 잠근다.
            for key in sorted(rows | private):
                await _lock_key(conn, ".".join(self.namespace), key)
            if private:
                # FOR SHARE는 저장이 끝날 때까지 철회를 기다리게 한다.
                agreed = await conn.execute(
                    "SELECT 1 FROM store WHERE prefix=%s AND key=%s AND value=%s FOR SHARE",
                    (".".join(self.consent_namespace), CONSENT_KEY, Jsonb(expected)),
                )
                if await agreed.fetchone():
                    rows |= private
                    refused = 0
            if before_write:
                await before_write()
            saved = 0
            for key, value in rows.items():
                saved += await self.store.put_memory(conn, self.namespace, key, value, said_at)
            if request_id:
                prefix = ".".join(self.received_namespace)
                await conn.execute(
                    "INSERT INTO store (prefix, key, value, created_at) "
                    "VALUES (%s, %s, '{}'::jsonb, %s) ON CONFLICT DO NOTHING",
                    (prefix, _request_key(request_id), said_at),
                )
                stages = [_request_key(request_id, stage) for stage in (STARTED, FORGETTING)]
                await conn.execute(
                    "DELETE FROM store WHERE prefix=%s AND key = ANY(%s)", (prefix, stages)
                )
        return Saved(saved, refused)

    async def replace(
        self,
        key: str,
        memory: Memory,
        *,
        sensitive: bool,
        consent: SensitiveConsent,
        before_write: BeforeWrite | None = None,
    ) -> str | None:
        """글을 고치고 새 키를 반환한다. 그사이 지워졌거나 기간이 끝났으면 저장하지 않고 None이다.

        옛 글은 남기지 않는다. 옛 키에는 삭제 표시를 남겨 처음 저장한 실행이 되살리지 못하게 한다.
        말한 순서는 그대로 둔다. 민감정보는 consent가 지금도 유효한 동의일 때만 저장한다.
        """
        new = f"{SENSITIVE if sensitive else ''}{uuid4()}"
        value, expected = memory.model_dump(mode="json"), consent.model_dump(mode="json")
        if sensitive and not consent.agreed:
            raise ConsentRequired
        forgotten = _forgotten(self.namespace)
        pool = getattr(self.store, "conn", None)
        if pool is None:
            if before_write:
                await before_write()
            # 메모리 저장소의 동기 호출 사이에는 다른 작업이 끼어들지 않는다.
            chosen = self.store.get(self.consent_namespace, CONSENT_KEY)
            if sensitive and (chosen is None or chosen.value != expected):
                raise ConsentRequired
            old = self.store.get(self.namespace, key)
            if old is None or self.store.get(forgotten, _marker_key(key)):
                return None
            if not is_active(Memory.model_validate(old.value), datetime.now(UTC)):
                return None
            self.store.put(self.namespace, new, value, index=False)
            moved = self.store.get(self.namespace, new)
            moved.created_at, moved.updated_at = old.created_at, old.updated_at
            self.store.put(forgotten, _marker_key(key), {}, index=False)
            self.store.delete(self.namespace, key)
            return new
        prefix, marker = ".".join(self.namespace), ".".join(forgotten)
        async with pool.connection() as conn, conn.transaction():
            await _lock_key(conn, prefix, key)
            if sensitive:
                # FOR SHARE는 저장이 끝날 때까지 철회를 기다리게 한다.
                agreed = await conn.execute(
                    "SELECT 1 FROM store WHERE prefix=%s AND key=%s AND value=%s FOR SHARE",
                    (".".join(self.consent_namespace), CONSENT_KEY, Jsonb(expected)),
                )
                if not await agreed.fetchone():
                    raise ConsentRequired
            if before_write:
                await before_write()
            # 같은 행의 키와 글만 바꾼다. 순서를 정하는 시각은 그대로다.
            changed = await conn.execute(
                "UPDATE store SET key=%s, value=%s WHERE prefix=%s AND key=%s "
                "AND NOT EXISTS (SELECT 1 FROM store WHERE prefix=%s AND key=%s) "
                # 잠금을 기다리는 동안 기간이 끝났을 수 있어 지금 시각으로 확인한다.
                f"AND CASE WHEN {_VALID_END} "
                "THEN (value->>'expires_at')::timestamptz > clock_timestamp() ELSE true END",
                (new, Jsonb(value), prefix, key, marker, _marker_key(key)),
            )
            if not changed.rowcount:
                return None
            await _mark_forgotten(conn, marker, key)
        return new

    async def forget(self, keys: Iterable[str]) -> list[str]:
        """지워진 것이 확인된 키만 반환한다. 지워졌는지 확인할 수 없으면 예외가 난다."""
        forgotten = []
        local = not getattr(self.store, "atomic_memory_writes", False)
        marker = _forgotten(self.namespace)
        for key in keys:
            async with self._guard(key):
                if local:
                    await self.store.aput(marker, _marker_key(key), {}, index=False, ttl=None)
                try:
                    await self.store.adelete(self.namespace, key)
                except (Exception, asyncio.CancelledError) as error:
                    # 응답만 잃고 실제로는 지워졌을 수 있다.
                    present = await self.store.aget(self.namespace, key) is not None
                    digest = _marker_key(key)
                    if local and present:
                        await self.store.adelete(marker, digest)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    if present:
                        continue
                    if await self.store.aget(marker, digest) is None:
                        raise
                forgotten.append(key)
        return forgotten
