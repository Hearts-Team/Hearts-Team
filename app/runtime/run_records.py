"""동의한 사용자의 실행 원문을 개선용으로 30일 보관한다. 실행은 저장을 기다리지 않는다."""

import asyncio
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from langchain_core.messages import BaseMessage, BaseMessageChunk
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import AwareDatetime, BaseModel, Field

from app.contracts import Scope
from app.memory.extraction import SECRET

logger = logging.getLogger(__name__)
CONSENT_KEY = "choice"
MAX_PENDING = 200
_CLOSE_SECONDS = 5
# 사진과 파일의 원본, 암호화된 추론은 글이 아니다.
_BINARY = {"image", "image_url", "input_image", "file", "input_file", "audio", "media", "document"}
_BASE64 = re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]+")
# 제공자가 만든 호출 ID는 비밀값 형식과 닮았지만, 툴콜과 결과를 잇는 데 필요하다.
_CALL_IDS = {"tool_call_id", "call_id"}
_CALL_ID = re.compile(r"[\w-]{1,128}", re.ASCII)
# 이름만으로 비밀값인 항목. 토큰 수를 세는 input_tokens 같은 이름은 제외한다.
_SECRET_NAME = (
    r"[\w-]*(?:password|passwd|passcode|secret|api[_-]?key|token|authorization)"
    r"|(?:[\w-]*[_-])?otp|비밀\s*번호|인증\s*(?:번호|코드)|카드\s*번호|주민등록번호"
)
_SECRET_KEY = re.compile(rf"^(?:{_SECRET_NAME})$", re.IGNORECASE)
# 글 안에 다시 JSON으로 들어 있는 값. 따옴표가 이스케이프된 경우도 본다.
_NAMED_SECRET = re.compile(
    rf"""(\\*["'](?:{_SECRET_NAME})\\*["']\s*:\s*)"""
    r"""(?:\\+"(?:(?!\\+").)*\\+"|"(?:\\.|[^"\\])*"|'[^']*'|[^\s,}\]"'\\]+)""",
    re.IGNORECASE | re.DOTALL,
)
type Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS runtime.run_records (
        record_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_id uuid NOT NULL,
        user_id uuid NOT NULL,
        assistant_id uuid NOT NULL,
        at timestamptz NOT NULL,
        kind text NOT NULL,
        role text,
        skill text,
        guide text,
        release text NOT NULL,
        data jsonb NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS run_records_at ON runtime.run_records (at)",
    "CREATE INDEX IF NOT EXISTS run_records_run ON runtime.run_records (run_id, record_id)",
    "CREATE INDEX IF NOT EXISTS run_records_owner ON runtime.run_records (user_id, assistant_id)",
)


def consent_prefix(scope: Scope) -> str:
    return f"record_consent.{scope.user_id}.{scope.assistant_id}"


class RecordConsent(BaseModel):
    """decided_at이 없으면 아직 고르지 않았으며 동의하지 않은 것으로 본다."""

    agreed: bool = False
    decided_at: AwareDatetime | None = None


def _clean(text: str) -> str:
    # PostgreSQL의 jsonb는 NUL과 짝이 없는 서로게이트를 받지 않는다.
    return text.replace("\x00", "").encode("utf-8", "replace").decode()


def snapshot(value: Any) -> Any:
    """지금 모습을 복사한다. 뒤에 바뀌어도 기록은 그대로이고, 첨부 원본은 대기열에 넣지 않는다."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, BaseMessage):
        kept = {"type": value.type, "content": value.content}
        for name in ("name", "tool_calls", "tool_call_id", "invalid_tool_calls"):
            if found := getattr(value, name, None):
                kept[name] = found
        return snapshot(kept)
    if isinstance(value, BaseModel):
        return snapshot(value.model_dump(mode="json"))
    if isinstance(value, dict):
        # 도구 인자의 type에는 목록처럼 해시할 수 없는 값도 올 수 있다.
        kind = value.get("type")
        if isinstance(kind, str) and kind in _BINARY:
            return {"type": kind, "omitted": True}
        return {str(k): snapshot(v) for k, v in value.items() if k != "encrypted_content"}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if items and all(isinstance(item, BaseMessageChunk) for item in items):
            # 스트림은 조각으로 넘어온다. 비밀값이 조각 경계에 걸리지 않게 합친다.
            return snapshot(items[0] + items[1:] if len(items) > 1 else items[0])
        return [snapshot(item) for item in items]
    return str(value)


def masked(value: Any) -> Any:
    """snapshot의 글에서 비밀값 형식을 가린다."""
    if isinstance(value, str):
        text = _NAMED_SECRET.sub(r"\1[가림]", _BASE64.sub("[파일]", _clean(value)))
        return SECRET.sub("[가림]", text)
    if isinstance(value, dict):
        ids = _CALL_IDS | ({"id"} if value.get("type") == "tool_call" else set())
        kept = {}
        for key, item in value.items():
            if _SECRET_KEY.search(key) and item not in (None, "", [], {}):
                kept[_clean(key)] = "[가림]"
            elif key in ids and isinstance(item, str) and _CALL_ID.fullmatch(item):
                kept[key] = item
            else:
                kept[_clean(key)] = masked(item)
        return kept
    if isinstance(value, list):
        return [masked(item) for item in value]
    return value


@dataclass(frozen=True)
class _Row:
    scope: Scope
    run_id: UUID
    at: datetime
    kind: str
    role: str | None
    skill: str | None
    guide: str | None
    data: dict[str, Any]
    started_at: datetime | None = None


class RunRecords:
    """한 작업이 순서대로 쓴다. 저장에 실패하거나 밀리면 기록만 버린다."""

    def __init__(self, pool: Pool):
        self._pool = pool
        self._queue: asyncio.Queue[_Row] = asyncio.Queue(MAX_PENDING)
        self._release = os.getenv("HEARTS_RELEASE", "") or "unknown"
        # 동의하지 않은 사용자의 원문은 대기열에도 넣지 않는다. 저장 여부는 쓰는 SQL이 다시 확인한다.
        self._agreed: set[str] = set()

    def bind(
        self, scope: Scope, run_id: UUID, *, started_at: datetime | None = None
    ) -> Callable[..., None] | None:
        owner = consent_prefix(scope)
        if owner not in self._agreed:
            return None

        def record(
            kind: str,
            *,
            role: str | None = None,
            skill: str | None = None,
            guide: str | None = None,
            **data: Any,
        ) -> None:
            if started_at is not None and owner not in self._agreed:
                return
            if self._queue.full():
                logger.warning("실행 원문 저장이 밀려 한 건을 버렸습니다.")
                return
            try:
                kept = snapshot(data)
            except Exception as exc:
                logger.warning("실행 원문 복사 실패 (%s)", type(exc).__name__)
                return
            self._queue.put_nowait(
                _Row(scope, run_id, datetime.now(UTC), kind, role, skill, guide, kept, started_at)
            )

        return record

    async def _write(self, row: _Row) -> None:
        # 긴 화면 글을 가리는 동안 다른 요청의 이벤트 루프를 막지 않는다.
        data = Jsonb(await asyncio.to_thread(masked, row.data))
        async with self._pool.connection() as conn:
            # 철회와 탈퇴는 이 행을 고치거나 지운 뒤에 원문을 지운다. 같은 행을 잠가 그 뒤에는
            # 쓰지 않고, 철회했다가 다시 동의해도 동의하기 전의 원문은 버린다.
            await conn.execute(
                """
                WITH agreed AS (
                    SELECT 1 FROM runtime.store WHERE prefix=%s AND key=%s
                       AND value->'agreed'='true'::jsonb
                       AND (value->>'decided_at')::timestamptz <= %s FOR SHARE
                )
                INSERT INTO runtime.run_records
                    (run_id,user_id,assistant_id,at,kind,role,skill,guide,release,data)
                SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s FROM agreed
                """,
                (
                    consent_prefix(row.scope),
                    CONSENT_KEY,
                    # 실제 조회 도중 철회한 뒤 다시 동의해도 이전 실행의 원문은 저장하지 않는다.
                    row.started_at or row.at,
                    row.run_id,
                    row.scope.user_id,
                    row.scope.assistant_id,
                    row.at,
                    row.kind,
                    row.role,
                    row.skill,
                    row.guide,
                    self._release,
                    data,
                ),
            )

    async def _drain(self) -> None:
        while True:
            row = await self._queue.get()
            try:
                await self._write(row)
            except Exception as exc:
                # 예외 본문에 원문이 들어갈 수 있다.
                logger.warning("실행 원문 저장 실패 (%s)", type(exc).__name__)
            finally:
                self._queue.task_done()

    @asynccontextmanager
    async def writing(self) -> AsyncGenerator[None]:
        async with self._pool.connection() as conn:
            rows = await conn.execute(
                "SELECT prefix FROM runtime.store WHERE starts_with(prefix,'record_consent.') "
                "AND key=%s AND value->'agreed'='true'::jsonb",
                (CONSENT_KEY,),
            )
            self._agreed = {row["prefix"] for row in await rows.fetchall()}
        worker = asyncio.create_task(self._drain())
        try:
            yield
        finally:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await self._queue.join()
            except TimeoutError:
                logger.warning("종료 전에 실행 원문을 모두 저장하지 못했습니다.")
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def consent(self, scope: Scope) -> RecordConsent:
        async with self._pool.connection() as conn:
            rows = await conn.execute(
                "SELECT value FROM runtime.store WHERE prefix=%s AND key=%s",
                (consent_prefix(scope), CONSENT_KEY),
            )
            row = await rows.fetchone()
        return RecordConsent.model_validate(row["value"]) if row else RecordConsent()

    async def decide(self, scope: Scope, agreed: bool) -> RecordConsent:
        """동의하지 않으면 이미 남긴 원문도 같은 트랜잭션에서 지운다."""
        prefix = consent_prefix(scope)
        if not agreed:
            self._agreed.discard(prefix)
        decided = RecordConsent(agreed=agreed, decided_at=datetime.now(UTC))
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO runtime.store (prefix,key,value) VALUES (%s,%s,%s) "
                "ON CONFLICT (prefix,key) DO UPDATE SET value=EXCLUDED.value, updated_at=now() "
                # 이미 동의했으면 처음 시각을 지킨다. 시각이 늦어지면 그 전의 원문을 쓰지 못한다.
                "WHERE store.value->'agreed' <> EXCLUDED.value->'agreed'",
                (prefix, CONSENT_KEY, Jsonb(decided.model_dump(mode="json"))),
            )
            if not agreed:
                await conn.execute(
                    "DELETE FROM runtime.run_records WHERE user_id=%s AND assistant_id=%s",
                    (scope.user_id, scope.assistant_id),
                )
        if agreed:
            self._agreed.add(prefix)
        return await self.consent(scope)

    async def search(self, wanted: "RecordFilter") -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await search_records(conn, wanted)

    async def read(self, run_id: UUID) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            return await read_record(conn, run_id)

    async def annotate(self, run_id: UUID, text: str) -> bool:
        async with self._pool.connection() as conn:
            return await annotate_record(conn, run_id, text)


class RecordFilter(BaseModel):
    """실행 하나를 찾는 조건. 비운 조건은 쓰지 않는다."""

    days: int = Field(default=7, ge=1, le=30)
    text: str | None = Field(default=None, min_length=1, max_length=200)
    role: str | None = None
    skill: str | None = None
    guide: str | None = None
    status: str | None = None
    limit: int = Field(default=30, ge=1, le=200)


async def search_records(conn: AsyncConnection[dict[str, Any]], wanted: RecordFilter):
    """실행마다 한 행. 판정하지 않고 요청, 붙은 태그와 결말만 모은다."""
    rows = await conn.execute(
        """
        SELECT run_id, left(user_id::text, 8) AS owner, min(at) AS started_at,
               max(at) AS last_at, min(release) AS release,
               (array_agg(data->>'message' ORDER BY record_id)
                   FILTER (WHERE kind='request'))[1] AS request,
               array_agg(DISTINCT role) FILTER (WHERE role IS NOT NULL) AS roles,
               array_agg(DISTINCT skill) FILTER (WHERE skill IS NOT NULL) AS skills,
               array_agg(DISTINCT guide) FILTER (WHERE guide IS NOT NULL) AS guides,
               array_agg(DISTINCT data->>'name') FILTER (WHERE kind='tool') AS tools,
               (array_agg(data->>'status' ORDER BY record_id DESC)
                   FILTER (WHERE kind='end'))[1] AS status,
               (array_agg(data->>'message' ORDER BY record_id DESC)
                   FILTER (WHERE kind='end'))[1] AS answer,
               array_agg(data->>'text' ORDER BY record_id) FILTER (WHERE kind='note') AS notes
          FROM runtime.run_records
         WHERE at > now() - %(age)s
         GROUP BY run_id, user_id
        HAVING (%(role)s::text IS NULL OR bool_or(role=%(role)s))
           AND (%(skill)s::text IS NULL OR bool_or(skill=%(skill)s))
           AND (%(guide)s::text IS NULL OR bool_or(guide=%(guide)s))
           AND (%(status)s::text IS NULL OR bool_or(kind='end' AND data->>'status'=%(status)s))
           AND (%(text)s::text IS NULL OR bool_or(strpos(lower(data::text), lower(%(text)s)) > 0))
         ORDER BY started_at DESC LIMIT %(limit)s
        """,
        wanted.model_dump() | {"age": timedelta(days=wanted.days)},
    )
    return await rows.fetchall()


async def read_record(conn: AsyncConnection[dict[str, Any]], run_id: UUID):
    rows = await conn.execute(
        "SELECT at,kind,role,skill,guide,release,data FROM runtime.run_records "
        "WHERE run_id=%s ORDER BY record_id",
        (run_id,),
    )
    return await rows.fetchall()


async def annotate_record(conn: AsyncConnection[dict[str, Any]], run_id: UUID, text: str) -> bool:
    """나중에 확인한 원인과 고친 PR을 덧붙인다. 실행의 원문은 바꾸지 않는다."""
    rows = await conn.execute(
        """
        WITH first AS (
            SELECT * FROM runtime.run_records WHERE run_id=%s ORDER BY record_id LIMIT 1
        ), agreed AS (
            -- 철회나 탈퇴와 겹치면 그 뒤에 메모만 남지 않게 같은 동의 행을 잠근다.
            SELECT 1 FROM runtime.store, first
             WHERE prefix='record_consent.' || user_id || '.' || assistant_id AND key=%s
               AND value->'agreed'='true'::jsonb
               AND (value->>'decided_at')::timestamptz <= at FOR SHARE OF store
        )
        INSERT INTO runtime.run_records (run_id,user_id,assistant_id,at,kind,release,data)
        SELECT run_id,user_id,assistant_id,at,'note',release,%s FROM first, agreed
        """,
        (run_id, CONSENT_KEY, Jsonb({"text": masked(text)})),
    )
    return rows.rowcount == 1


async def delete_expired_records(conn: AsyncConnection) -> int:
    rows = await conn.execute(
        "DELETE FROM runtime.run_records WHERE at <= now() - interval '30 days'"
    )
    return rows.rowcount
