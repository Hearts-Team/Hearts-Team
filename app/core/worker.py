"""7a Worker가 시작한 호출에만 적용하는 실행권 확인."""

from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.runtime.worker_turn import TurnLease

active_turn: ContextVar["TurnLease | None"] = ContextVar("active_turn", default=None)


@asynccontextmanager
async def guard_commit(conn):
    """같은 DB 연결에서 커밋 직전에 확인한다. 실패하면 업무 변경도 함께 롤백된다."""
    yield
    if (lease := active_turn.get()) and lease.pool:
        async with lease.transaction(connection=conn):
            pass
