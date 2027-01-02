"""중단 후 재개할 실행 상태 저장."""

import asyncio
import hashlib
import os
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import Context
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
from psycopg import AsyncConnection, Error
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.contracts import Scope, TimeWindow
from app.core.config import RUNTIME_RETENTION_MINUTES, GatewayPolicy
from app.core.key_usage import UsageLedger
from app.core.metrics import MetricsLedger
from app.core.quota import QuotaManager
from app.integration.connectors.google_calendar import ListedEvent
from app.integration.files import Blobs, delete_expired_files, memory_files, open_blobs
from app.memory.idempotency import delete_expired_operations
from app.memory.store import MemoryPostgresStore, delete_expired_memories

from .activity import ActivityHistory
from .queued_turn import TurnQueue
from .run_records import SCHEMA as RECORDS_SCHEMA
from .run_records import RunRecords, delete_expired_records

if TYPE_CHECKING:
    from .check_state import ClosedCheck
    from .runs import RunRecord

RUNS = ("runs",)
_SWEEP_BATCHES = 10
_SERVER_LOCK = (0x48525453, 1)  # HRTS. CheckStore의 단일 bigint 잠금과 겹치지 않는다.


def decode_run_entry(
    key: str, value: dict, updated_at: datetime
) -> "RunRecord | ClosedCheck | None":
    """기존 종료 표시만 삭제 대상으로 분류한다. 서로 섞인 형식은 복구하지 않는다."""
    from .check_state import ClosedCheck
    from .runs import RunRecord

    if not isinstance(value, dict):
        raise ValueError("잘못된 실행 기록입니다.")
    if "closed_check" in value:
        if len(value) != 1:
            raise ValueError("종료 결과와 활성 실행이 섞여 있습니다.")
        closed = ClosedCheck.model_validate(value["closed_check"])
        if str(closed.run_id) != key:
            raise ValueError("다른 실행의 종료 기록입니다.")
        return closed
    return RunRecord.for_restore(key, value, updated_at)


async def saved_progress(cur, scope: Scope, run_id: UUID):
    """구형 실행의 첫 화면만 복원한다. 체크포인트 실행과 TTL 갱신은 하지 않는다."""
    from psycopg.types.json import Jsonb

    from .events import EventHistory
    from .runs import RunRecord

    key = str(run_id)
    await cur.execute(
        """SELECT value,updated_at FROM store WHERE prefix=%s AND key=%s
           AND value->'task'->'scope'=%s AND expires_at>clock_timestamp()
           AND updated_at>clock_timestamp()-interval '2 hours' FOR SHARE""",
        (RUNS[0], key, Jsonb(scope.model_dump(mode="json"))),
    )
    row = await cur.fetchone()
    if not row:
        return None
    record = decode_run_entry(key, row["value"], row["updated_at"])
    if not isinstance(record, RunRecord) or record.task.scope != scope:
        return None
    history = EventHistory(run_id, record.task.task_id)
    history.extend(
        record.events,
        last_sse_id=record.last_sse_id,
        trace_sequence=(record.trace or {}).get("sequence", 0),
    )
    return record


class RuntimeStore(MemoryPostgresStore):
    """만료된 실행과 해당 LangGraph 스레드를 같은 트랜잭션에서 정리한다."""

    # 설정하지 않으면 첨부 기록을 그대로 둔다. 원본을 지울 수 없는데 기록만 지우면 찾지 못한다.
    blobs: Blobs | None = None

    async def shorten_legacy_retention(self) -> None:
        # 기본 TTL 변경만으로는 이미 저장된 행의 만료 시각이 바뀌지 않는다.
        # 마지막 쓰기 기준으로 줄이되 만료된 기록을 되살리거나 활동 기한을 바꾸지 않는다.
        async with self.conn.connection() as conn:
            await conn.execute(
                "UPDATE store SET ttl_minutes = %(minutes)s, "
                "expires_at = LEAST(expires_at, updated_at + make_interval(mins => %(minutes)s)) "
                "WHERE prefix IN ('runs', 'phone_calls') AND ttl_minutes > %(minutes)s",
                {"minutes": RUNTIME_RETENTION_MINUTES},
            )

    async def has_live_run(self, run_id: UUID | str) -> bool:
        # 본문 전체를 불러오거나 보관 기한을 연장하지 않는다.
        async with self.conn.connection() as conn:
            row = await conn.execute(
                "SELECT 1 FROM store WHERE prefix=%s AND key=%s "
                "AND (expires_at IS NULL OR expires_at > now())",
                (RUNS[0], str(run_id)),
            )
            return await row.fetchone() is not None

    async def sweep_ttl(self) -> int:
        # 다른 종류의 정리는 계속하되 실패는 주기 작업에 돌려준다.
        removed = 0
        errors = []
        sweeps = [
            _delete_expired_reports,
            delete_expired_records,
            _delete_expired_items,
            delete_expired_memories,
            _delete_expired_runs,
            delete_expired_operations,
        ]
        if self.blobs is not None:
            # 외부 저장소를 기다리므로 마지막에 둔다.
            sweeps.append(partial(delete_expired_files, store=self, blobs=self.blobs))
        for sweep in sweeps:
            try:
                async with self.conn.connection() as conn:
                    removed += await sweep(conn)
            except Exception as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("만료 항목 정리에 실패했습니다.", errors)
        return removed


async def _delete_expired_reports(conn: AsyncConnection) -> int:
    rows = await conn.execute(
        "DELETE FROM runtime.answer_reports WHERE created_at <= now() - interval '30 days'"
    )
    return rows.rowcount


async def _delete_expired_items(conn: AsyncConnection) -> int:
    removed = 0
    for _ in range(_SWEEP_BATCHES):
        rows = await conn.execute(
            "WITH expired AS ("
            "SELECT ctid FROM store WHERE expires_at <= now() AND prefix <> %s "
            "ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED) "
            "DELETE FROM store USING expired WHERE store.ctid = expired.ctid",
            RUNS,
        )
        removed += rows.rowcount
        if rows.rowcount < 100:
            break
    return removed


async def _delete_expired_runs(conn: AsyncConnection) -> int:
    saver = AsyncPostgresSaver(conn)
    removed = 0
    # 실패하면 해당 묶음의 실행 기록도 롤백되어 다음 수거에서 다시 찾을 수 있다.
    for _ in range(_SWEEP_BATCHES):
        async with conn.transaction():
            rows = await conn.execute(
                "SELECT key FROM store WHERE prefix=%s AND expires_at <= now() "
                "ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED",
                RUNS,
            )
            keys = [row["key"] for row in await rows.fetchall()]
            if not keys:
                break
            for key in keys:
                await saver.adelete_thread(key)
            deleted = await conn.execute(
                "DELETE FROM store WHERE prefix=%s AND key=ANY(%s)", (RUNS[0], keys)
            )
            removed += deleted.rowcount
        if len(keys) < 100:
            break
    return removed


type QueueIdentity = tuple[bytes, str, UUID | None, UUID | None, str | None, str | None]


def queue_identity(
    message: str,
    mode: str,
    previous: UUID | None,
    key: UUID | None,
    browser_route: str | None = None,
    phone_route: str | None = None,
) -> QueueIdentity:
    # 최초 저장과 재조회가 모두 미확정인 동안에만 메모리에 둔다. 본문은 복사하지 않는다.
    return (
        hashlib.sha256(message.encode()).digest(),
        mode,
        previous,
        key,
        browser_route,
        phone_route,
    )


@dataclass(frozen=True)
class UnconfirmedRun:
    run_id: UUID
    timer: asyncio.TimerHandle
    llm_gateway: GatewayPolicy | None
    queued: QueueIdentity | None = field(default=None, repr=False)


@dataclass(frozen=True)
class IsolatedRequest:
    rows: frozenset[str]
    timer: asyncio.TimerHandle


@dataclass(frozen=True)
class Storage:
    """saver는 그래프의 진행 상태, store는 실행과 통화의 기록을 보관한다."""

    saver: BaseCheckpointSaver
    store: BaseStore
    activities: ActivityHistory = field(default_factory=ActivityHistory)
    usage: UsageLedger = field(default_factory=UsageLedger)
    metrics: MetricsLedger = field(default_factory=MetricsLedger)
    quotas: QuotaManager = field(default_factory=QuotaManager)
    shared: bool = False
    # 동의한 사용자의 실행 원문. PostgreSQL이 없으면 남기지 않는다.
    records: RunRecords | None = field(default=None, repr=False, compare=False)
    # 첨부 원본의 저장소. None이면 첨부를 받지 않는다.
    blobs: Blobs | None = field(default=None, repr=False, compare=False)
    # 본문을 메모리에 두는 업로드의 수를 제한한다. 느린 연결 몇 개가 자리를 모두 차지하지 않게 여유를 둔다.
    upload_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(8), repr=False, compare=False
    )
    # 저장 여부를 모르는 행만 추적한다. 요청 본문과 실행 객체는 보관하지 않는다.
    unconfirmed: dict[tuple[Scope, UUID], UnconfirmedRun] = field(default_factory=dict, repr=False)
    # 요청 ID가 유실된 행도 큐의 최초 접수 키로 대조한다.
    isolated: dict[tuple[Scope, str], IsolatedRequest] = field(default_factory=dict, repr=False)
    # 메모리 저장소에서 접수 키와 실행 행을 함께 검사하고 한 번에 쓴다.
    check_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    venue_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    turns: TurnQueue | None = field(default=None, repr=False, compare=False)
    widget_events: dict[Scope, asyncio.Event] = field(
        default_factory=dict, repr=False, compare=False
    )

    # 기억이나 일정으로 만든 글을 따로 보관하는 기능이 등록한다. 근거가 사라진 글을 바로 지운다.
    evidence_listeners: list[Callable[[Scope], None]] = field(
        default_factory=list, repr=False, compare=False
    )
    # 위젯이 등록한다. 본인이 연결한 Google 기본 캘린더를 그 서버 메모리의 토큰으로 읽는다.
    calendar_readers: list[
        Callable[[Scope, TimeWindow], Awaitable[tuple[ListedEvent, ...] | None]]
    ] = field(default_factory=list, repr=False, compare=False)
    # Run을 만들지 않는 앱 대화의 처리 중 상태만 해당 서버 메모리에 둔다.
    live_conversations: dict[object, tuple[Scope, str, datetime]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def refresh_widgets(self, scope: Scope) -> None:
        if event := self.widget_events.get(scope):
            event.set()

    def evidence_changed(self, scope: Scope) -> None:
        """기억이나 일정을 저장하거나 지운 뒤 부른다. 위젯도 두 자료를 모두 쓴다."""
        self.refresh_widgets(scope)
        for notify in self.evidence_listeners:
            notify(scope)

    def remember_unconfirmed(
        self,
        scope: Scope,
        request_id: UUID,
        run_id: UUID,
        llm_gateway: GatewayPolicy | None,
        queued: QueueIdentity | None = None,
    ) -> None:
        key = (scope, request_id)
        self.forget_unconfirmed(scope, request_id)
        timer = asyncio.get_running_loop().call_later(
            RUNTIME_RETENTION_MINUTES * 60, self.unconfirmed.pop, key, None
        )
        self.unconfirmed[key] = UnconfirmedRun(run_id, timer, llm_gateway, queued)

    def forget_unconfirmed(self, scope: Scope, request_id: UUID) -> None:
        if previous := self.unconfirmed.pop((scope, request_id), None):
            previous.timer.cancel()

    def isolate_request(self, key: tuple[Scope, str], rows: set[str]) -> None:
        # 저장 여부가 불명인 첫 시도와 달리 재전송으로 기존 행을 덮어쓰면 안 된다.
        if previous := self.isolated.get(key):
            rows = rows.union(previous.rows)
            previous.timer.cancel()
        timer = asyncio.get_running_loop().call_later(
            RUNTIME_RETENTION_MINUTES * 60, self.isolated.pop, key, None, context=Context()
        )
        self.isolated[key] = IsolatedRequest(frozenset(rows), timer)

    async def release_deleted(self, key: tuple[Scope, str]) -> frozenset[str]:
        if not (entry := self.isolated.get(key)):
            return frozenset()
        for row in entry.rows:
            if isinstance(self.store, RuntimeStore):
                present = await self.store.has_live_run(row)
            else:
                present = await self.store.aget(RUNS, row, refresh_ttl=False) is not None
            if present:
                return frozenset()
        if self.isolated.get(key) is entry:
            self.isolated.pop(key).timer.cancel()
            return entry.rows
        return frozenset()


def memory_storage() -> Storage:
    return Storage(InMemorySaver(), InMemoryStore())


def _runtime_url() -> str:
    url = os.getenv("RUNTIME_DATABASE_URL", "").strip()
    if url and not url.startswith("postgresql://"):
        raise RuntimeError("RUNTIME_DATABASE_URL에는 postgresql 형식의 주소가 필요합니다.")
    return url


@asynccontextmanager
async def runtime_owner() -> AsyncIterator[AsyncConnection | None]:
    """복원 전부터 종료 저장까지 중복 기동을 막는다. 분산 실행권을 부여하지 않는다."""
    url = _runtime_url()
    if not url:
        yield
        return

    async with AsyncExitStack() as stack:
        # 세션 잠금을 작업 풀에 반환하지 않는다. 잠금 대기 없이 기동을 거절한다.
        try:
            async with asyncio.timeout(6):
                conn = await stack.enter_async_context(
                    await AsyncConnection.connect(
                        url,
                        autocommit=True,
                        connect_timeout=3,
                        application_name="hearts-runtime-owner",
                        options="-c statement_timeout=3000",
                    )
                )
                locked = await conn.execute("SELECT pg_try_advisory_lock(%s, %s)", _SERVER_LOCK)
                if await locked.fetchone() != (True,):
                    raise RuntimeError("이 Runtime DB를 사용하는 API 서버가 이미 있습니다.")
        except (Error, TimeoutError):
            raise RuntimeError("Runtime DB의 서버 잠금을 확인할 수 없습니다.") from None

        if sys.platform == "linux":
            # 같은 컨테이너의 워커는 DB 연결이 끊겨도 서로 복원하지 않는다.
            # abstract 주소만 점유한다. listen하지 않고 파일도 남기지 않는다.
            info = conn.info
            endpoint = f"{info.host}\0{info.port}\0{info.dbname}".encode()
            lease = stack.enter_context(socket.socket(socket.AF_UNIX))
            try:
                lease.bind(b"\0hearts-runtime-" + hashlib.sha256(endpoint).digest())
            except OSError:
                raise RuntimeError("Runtime DB의 로컬 워커 잠금을 얻을 수 없습니다.") from None

        yield conn


@asynccontextmanager
async def open_storage() -> AsyncIterator[Storage]:
    """RUNTIME_DATABASE_URL이 없으면 메모리에만 저장하며 재시작 후 이어 갈 수 없다."""
    url = _runtime_url()
    value = os.getenv("HEARTS_ACTIVITY_RETENTION_MINUTES", "").strip()
    minutes = None
    if value:
        # store.ttl_minutes는 PostgreSQL의 32비트 정수다.
        if not url or not value.isascii() or not value.isdecimal() or len(value) > 10:
            raise ValueError("활동 내역 보관 시간(분)은 PostgreSQL과 양의 정수가 필요합니다.")
        minutes = int(value)
        if not 0 < minutes <= 2_147_483_647:
            raise ValueError("활동 내역 보관 시간(분)이 허용 범위를 벗어났습니다.")
    blobs = await asyncio.to_thread(open_blobs, durable=bool(url))
    if not url:
        storage = memory_storage()
        if blobs is None:
            yield storage
            return
        storage = replace(storage, blobs=blobs)
        async with memory_files(storage.store, blobs):
            yield storage
        return
    async with AsyncConnectionPool(
        url,
        min_size=1,
        max_size=4,
        timeout=10,
        open=False,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": 3,
            # 전용 계정이 소유한 스키마만 사용한다. 테이블은 LangGraph가 만들고 갱신한다.
            "options": "-c search_path=runtime -c statement_timeout=5000",
        },
    ) as pool:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        ttl = {
            "default_ttl": RUNTIME_RETENTION_MINUTES,
            "refresh_on_read": False,
            "omit_expired": True,
        }
        async with RuntimeStore(pool, ttl=ttl) as store:
            await store.setup()
            async with pool.connection() as conn:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS runtime.answer_reports (
                        report_id uuid PRIMARY KEY,
                        user_id uuid NOT NULL,
                        assistant_id uuid NOT NULL,
                        reason text NOT NULL,
                        answer varchar(8000) NOT NULL,
                        details varchar(500) NOT NULL,
                        created_at timestamptz NOT NULL DEFAULT now()
                    )
                """)
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS answer_reports_created "
                    "ON runtime.answer_reports (created_at)"
                )
                for statement in RECORDS_SCHEMA:
                    await conn.execute(statement)
            await store.shorten_legacy_retention()
            store.blobs = blobs
            await store.start_ttl_sweeper()
            # 활동은 기록마다 별도 TTL을 지정한다. 기억은 ttl=None으로 저장하고 기억에 적힌 만료 시각으로 지운다.
            history = ActivityHistory(store, minutes=minutes) if minutes else ActivityHistory()
            turns = TurnQueue(url)
            records = RunRecords(pool)
            try:
                async with records.writing():
                    try:
                        yield Storage(
                            saver, store, history, blobs=blobs, turns=turns, records=records
                        )
                    finally:
                        # 대기열의 마지막 실행이 남긴 원문까지 저장한 뒤 닫는다.
                        await turns.close()
            finally:
                await store.stop_ttl_sweeper()
