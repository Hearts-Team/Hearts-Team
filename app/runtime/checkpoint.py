"""중단 후 재개할 실행 상태 저장."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.contracts import Scope
from app.core.config import RUNTIME_RETENTION_MINUTES
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaManager
from app.memory.store import delete_expired_memories

from .activity import ActivityHistory

if TYPE_CHECKING:
    from .check_state import ClosedCheck
    from .runs import RunRecord

RUNS = ("runs",)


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


class RuntimeStore(AsyncPostgresStore):
    """만료된 실행과 해당 LangGraph 스레드를 같은 트랜잭션에서 정리한다."""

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

    async def has_live_run(self, run_id: UUID) -> bool:
        # 본문 전체를 불러오거나 보관 기한을 연장하지 않는다.
        async with self.conn.connection() as conn:
            row = await conn.execute(
                "SELECT 1 FROM store WHERE prefix=%s AND key=%s "
                "AND (expires_at IS NULL OR expires_at > now())",
                (RUNS[0], str(run_id)),
            )
            return await row.fetchone() is not None

    async def sweep_ttl(self) -> int:
        async with self.conn.connection() as conn:
            # 실행 외의 만료 항목은 그래프 정리 실패에 영향을 받지 않는다.
            others = await conn.execute(
                "DELETE FROM store WHERE expires_at <= now() AND prefix <> %s", RUNS
            )
            removed = others.rowcount + await delete_expired_memories(conn)
            saver = AsyncPostgresSaver(conn)
            # 한 번에 잠그는 실행 수를 제한한다. 실패하면 해당 묶음의 실행 기록도
            # 롤백되어 다음 수거에서 다시 찾을 수 있고 그동안 조회에서는 제외된다.
            while True:
                async with conn.transaction():
                    rows = await conn.execute(
                        "SELECT key FROM store WHERE prefix=%s AND expires_at <= now() "
                        "ORDER BY expires_at LIMIT 100 FOR UPDATE SKIP LOCKED",
                        RUNS,
                    )
                    keys = [row["key"] for row in await rows.fetchall()]
                    if not keys:
                        return removed
                    for key in keys:
                        await saver.adelete_thread(key)
                    await conn.execute(
                        "DELETE FROM store WHERE prefix=%s AND key=ANY(%s)", (RUNS[0], keys)
                    )
                    removed += len(keys)


@dataclass(frozen=True)
class Storage:
    """saver는 그래프의 진행 상태, store는 실행과 통화의 기록을 보관한다."""

    saver: BaseCheckpointSaver
    store: BaseStore
    activities: ActivityHistory = field(default_factory=ActivityHistory)
    usage: UsageLedger = field(default_factory=UsageLedger)
    quotas: QuotaManager = field(default_factory=QuotaManager)
    shared: bool = False
    # 저장 여부를 모르는 행만 추적한다. 요청 본문과 실행 객체는 보관하지 않는다.
    unconfirmed: dict[tuple[Scope, UUID], tuple[UUID, asyncio.TimerHandle]] = field(
        default_factory=dict, repr=False
    )
    # 메모리 저장소에서 접수 키와 실행 행을 함께 검사하고 한 번에 쓴다.
    check_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    widget_events: dict[Scope, asyncio.Event] = field(
        default_factory=dict, repr=False, compare=False
    )

    def refresh_widgets(self, scope: Scope) -> None:
        if event := self.widget_events.get(scope):
            event.set()

    def remember_unconfirmed(self, scope: Scope, request_id: UUID, run_id: UUID) -> None:
        key = (scope, request_id)
        self.forget_unconfirmed(scope, request_id)
        timer = asyncio.get_running_loop().call_later(
            RUNTIME_RETENTION_MINUTES * 60, self.unconfirmed.pop, key, None
        )
        self.unconfirmed[key] = run_id, timer

    def forget_unconfirmed(self, scope: Scope, request_id: UUID) -> None:
        if previous := self.unconfirmed.pop((scope, request_id), None):
            previous[1].cancel()


def memory_storage() -> Storage:
    return Storage(InMemorySaver(), InMemoryStore())


@asynccontextmanager
async def open_storage() -> AsyncIterator[Storage]:
    """RUNTIME_DATABASE_URL이 없으면 메모리에만 저장하며 재시작 후 이어 갈 수 없다."""
    url = os.getenv("RUNTIME_DATABASE_URL", "").strip()
    value = os.getenv("HEARTS_ACTIVITY_RETENTION_MINUTES", "").strip()
    minutes = None
    if value:
        # store.ttl_minutes는 PostgreSQL의 32비트 정수다.
        if not url or not value.isascii() or not value.isdecimal() or len(value) > 10:
            raise ValueError("활동 내역 보관 시간(분)은 PostgreSQL과 양의 정수가 필요합니다.")
        minutes = int(value)
        if not 0 < minutes <= 2_147_483_647:
            raise ValueError("활동 내역 보관 시간(분)이 허용 범위를 벗어났습니다.")
    if not url:
        yield memory_storage()
        return
    if not url.startswith("postgresql://"):
        raise RuntimeError("RUNTIME_DATABASE_URL에는 postgresql 형식의 주소가 필요합니다.")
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
            await store.shorten_legacy_retention()
            await store.start_ttl_sweeper()
            # 활동은 기록마다 별도 TTL을 지정한다. 기억은 ttl=None으로 저장하고 기억에 적힌 만료 시각으로 지운다.
            history = ActivityHistory(store, minutes=minutes) if minutes else ActivityHistory()
            try:
                yield Storage(saver, store, history)
            finally:
                await store.stop_ttl_sweeper()
