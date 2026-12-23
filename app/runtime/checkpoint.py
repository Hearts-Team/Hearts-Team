"""중단 후 재개할 실행 상태 저장."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import NamedTuple

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres.aio import AsyncPostgresStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

# store에 마지막으로 쓴 뒤 보관하는 기간. 승인 대기 시간보다 길어야 한다. 끝난 실행은 바로 지운다.
RETENTION_MINUTES = 48 * 60


class Storage(NamedTuple):
    """saver는 그래프의 진행 상태, store는 실행과 통화의 기록을 보관한다."""

    saver: BaseCheckpointSaver
    store: BaseStore


def memory_storage() -> Storage:
    return Storage(InMemorySaver(), InMemoryStore())


@asynccontextmanager
async def open_storage() -> AsyncIterator[Storage]:
    """RUNTIME_DATABASE_URL이 없으면 메모리에만 저장하며 재시작 후 이어 갈 수 없다."""
    url = os.getenv("RUNTIME_DATABASE_URL", "").strip()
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
        ttl = {"default_ttl": RETENTION_MINUTES, "refresh_on_read": False}
        async with AsyncPostgresStore(pool, ttl=ttl) as store:
            await store.setup()
            await store.start_ttl_sweeper()
            yield Storage(saver, store)
