"""7a가 배정한 한 턴에만 Run과 그래프의 쓰기 권한을 부여한다."""

from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from uuid import UUID

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.contracts import Action, ApprovalStatus, ToolOutcome
from app.core.config import RUNTIME_RETENTION_MINUTES

from .queue.commands import Access, Request, Work
from .queue.jobs import current, locked
from .queue.store import one, owner
from .resume_turn import WaitConflict, _resume


@dataclass(repr=False)
class TurnLease:
    work: Work
    access: Access
    run_id: UUID
    key: UUID
    active: Callable[[], bool]
    pool: AsyncConnectionPool | None = None
    lost: bool = False

    def require(self, ok) -> None:
        if self.lost or not self.active() or not ok:
            self.lost = True
            raise WaitConflict

    async def check(self) -> None:
        self.require(True)
        try:
            await self.access.check()
        except Exception:
            self.lost = True
            raise WaitConflict from None
        self.require(True)

    @asynccontextmanager
    async def transaction(self, *, connection=None):
        # 정산·회수와 같은 순서로 잠근다. 외부 응답을 기다리며 잠금을 잡지 않는다.
        from .queued_turn import _KEY, _NAME

        self.require(True)
        ticket = self.work.ticket
        source = self.pool.connection() if connection is None else nullcontext(connection)
        async with source as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                run, row = await locked(cur, ticket)
                self.require(
                    current(run, row)
                    and row["entry_id"]
                    and run["handler"] == _KEY
                    and run["producer"] == "direct"
                    and run["task_id"] == self.work.task_id
                    and run["owner"] == self.work.scope.model_dump(mode="json")
                    and run["source_key"] == str(self.key)
                    and run["request"]
                    == Request(name=_NAME, input_id=self.work.input_id).model_dump(mode="json")
                )
                stored = await one(
                    cur,
                    """SELECT value FROM runtime.store WHERE prefix='runs' AND key=%s
                       AND value->'task'->'scope'=%s AND value->>'worker_turn'=%s
                       AND value->>'waiting'='false' AND expires_at>clock_timestamp()
                       FOR UPDATE""",
                    (str(self.run_id), owner(self.work.scope), str(self.key)),
                )
                self.require(stored and stored["value"]["run_id"] == str(self.run_id))
                yield cur, stored["value"]
                self.require(
                    await one(
                        cur,
                        """SELECT 1 FROM runtime.rt_ticket
                    WHERE claim_id=%s AND lease_until>clock_timestamp()""",
                        (ticket.claim_id,),
                    )
                )

    async def save(self, value: dict) -> None:
        async with self.transaction() as (cur, old):
            if value.get("waiting") is False:
                # 기억 처리 등 중간 저장에서도 원래 승인·접수의 연결을 유지한다.
                value = old | value
            await cur.execute(
                """UPDATE runtime.store SET value=%s, updated_at=clock_timestamp(),
                          expires_at=clock_timestamp()+make_interval(mins => %s), ttl_minutes=%s
                   WHERE prefix='runs' AND key=%s AND expires_at>clock_timestamp()""",
                (
                    Jsonb(value),
                    RUNTIME_RETENTION_MINUTES,
                    RUNTIME_RETENTION_MINUTES,
                    str(self.run_id),
                ),
            )
            self.require(cur.rowcount == 1)

    async def change(self, action: Action, outcome: ToolOutcome | None = None) -> None:
        """실제 전송 직전에만 원 실행에 티켓과 작업 ID를 남긴다. 조회는 전송 근거가 아니다."""
        try:
            await self._record(action, outcome)
        except WaitConflict:
            raise
        except Exception:
            # 전송 전 표식 저장이 불확실하면 전송하지 않는다. 전송 후에는 같은
            # 결과의 저장만 다시 대조한다. 계속 불확실하면 복구 원본을 보존한다.
            if outcome is not None:
                try:
                    await self._record(action, outcome)
                    return
                except Exception:
                    pass
            self.lost = True
            raise WaitConflict from None

    async def _record(self, action: Action, outcome: ToolOutcome | None) -> None:
        async with self.transaction() as (cur, value):
            record = _resume(self.work.scope, value)
            self.require(
                record.resume_input == self.work.input_id
                and record.approval
                and record.approval.status == ApprovalStatus.APPROVED
                and record.approval.action == action
            )
            claim = self.work.ticket.claim_id
            if outcome is None:
                self.require(not record.worker_claim)
                fields = {"worker_claim": str(claim), "worker_operation": str(action.operation_id)}
            else:
                if not record.worker_claim:
                    return
                self.require(
                    record.worker_claim == claim and record.worker_operation == action.operation_id
                )
                if record.worker_outcome:
                    self.require(record.worker_outcome == outcome)
                    return
                fields = {"worker_outcome": outcome.value}
            await cur.execute(
                """UPDATE runtime.store SET value=value || %s
                   WHERE prefix='runs' AND key=%s AND expires_at>clock_timestamp()""",
                (Jsonb(fields), str(self.run_id)),
            )
            self.require(cur.rowcount == 1)


class TurnSaver(AsyncPostgresSaver):
    """체크포인트와 노드별 쓰기를 실행권 검사와 같은 연결·거래에 넣는다."""

    def __init__(self, saver: AsyncPostgresSaver, lease: TurnLease):
        super().__init__(saver.conn, serde=saver.serde)
        self.lease = lease

    @asynccontextmanager
    async def _writer(self, config):
        self.lease.require(config["configurable"]["thread_id"] == str(self.lease.run_id))
        async with self.lease.transaction() as (cur, _):
            yield AsyncPostgresSaver(cur.connection, serde=self.serde)

    async def aput(self, config, *args, **kwargs):
        async with self._writer(config) as writer:
            return await writer.aput(config, *args, **kwargs)

    async def aput_writes(self, config, *args, **kwargs):
        async with self._writer(config) as writer:
            return await writer.aput_writes(config, *args, **kwargs)
