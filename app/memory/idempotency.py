"""논리 작업별 중복 실행 방지와 결과 기록."""

import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4
from weakref import WeakSet

from psycopg import AsyncConnection
from psycopg import Error as DatabaseError
from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.contracts import Action, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import ActionConflict, ExecutionClaim, StoredOperation
from app.contracts.operations import ResourceReadError
from app.core.config import RUNTIME_RETENTION_MINUTES

# Runtime 서버는 DB마다 하나다. 아직 제출할 호출이 들고 있는 실행권만 보호한다.
# 호출이 중단되거나 서버가 꺼지면 별도 해제 없이 DB의 보관 기한과 실행 기록만 남는다.
_owners: WeakSet[ExecutionClaim] = WeakSet()

logger = logging.getLogger(__name__)


def _digest(action: Action) -> bytes:
    raw = json.dumps(action.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).digest()


def action_digest(action: Action) -> bytes:
    """승인한 최종안과 실제 요청을 실행권 저장소와 같은 형식으로 대조한다."""
    return _digest(action)


async def _lock_operation(conn: AsyncConnection, operation_id: UUID) -> None:
    # FOR UPDATE만으로는 다른 트랜잭션이 생성 중인 행을 기다릴 수 없다.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"operation:{operation_id}",),
    )


async def _row(conn: AsyncConnection, action: Action, *, lock: bool = False):
    query = """SELECT digest_version, action_digest, state, payload
               FROM runtime.operation_store WHERE operation_id = %s"""
    if lock:
        query += " FOR UPDATE"
    async with conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(query, (action.operation_id,))
        return await cur.fetchone()


def _decode(row, action: Action) -> StoredOperation:
    version, digest, state, payload = row
    if version != 1 or digest != _digest(action):
        raise ActionConflict("이미 다른 내용으로 등록된 작업입니다.")
    if state == "in_progress":
        return "in_progress"
    model = Verification if state == "verification" else ToolResult
    saved = model.model_validate(payload)
    if saved.operation_id != action.operation_id:
        raise ActionConflict("저장된 작업이 일치하지 않습니다.")
    return saved


async def _read(
    conn: AsyncConnection, action: Action, *, lock: bool = False
) -> StoredOperation | None:
    row = await _row(conn, action, lock=lock)
    return _decode(row, action) if row else None


async def delete_expired_operations(conn: AsyncConnection) -> int:
    """마지막 쓰기부터 두 시간이 지나고 실행·복구 참조가 사라진 작업만 수거한다."""
    # 예약 기능이 없는 서버도 같은 Runtime 정리 작업을 사용한다.
    async with conn.cursor(row_factory=tuple_row) as cursor:
        await cursor.execute("SELECT to_regclass('runtime.operation_store')")
        if (await cursor.fetchone())[0] is None:
            return 0

        # 독립 큐를 설치한 DB에서만 미결 실행권의 영속 참조를 확인한다.
        await cursor.execute("""SELECT EXISTS(SELECT FROM information_schema.columns
            WHERE table_schema='runtime' AND table_name='rt_wait' AND column_name='operation_id')""")
        linked_queue = (await cursor.fetchone())[0]

    # Runtime이 먼저 만료된 실행을 지운다. 잠금이나 롤백으로 남은 행은 다음에 대조한다.
    # 종료 뒤에만 생성하는 예약처·일정 선택은 원래 종료 행보다 먼저 만료되지 않는다.
    active = [owner.operation_id for owner in _owners]
    removed = 0
    queue_refs = (
        "UNION ALL SELECT operation_id::text FROM runtime.rt_wait WHERE operation_id IS NOT NULL"
        if linked_queue
        else ""
    )
    for _ in range(10):
        rows = await conn.execute(
            """
            WITH linked AS (
                SELECT unnest(ARRAY[
                    value #>> '{approval,action,operation_id}',
                    value #>> '{check,execution,phone,action,operation_id}',
                    value #>> '{check,execution,calendar,action,operation_id}',
                    value #>> '{closed_check,execution,phone,action,operation_id}',
                    value #>> '{closed_check,execution,calendar,action,operation_id}',
                    value #>> '{closed_check,recheck,operation_id}'
                ]) AS id FROM runtime.store WHERE prefix = 'runs'
                {queue_refs}
            ), expired AS (
                SELECT operation_id FROM runtime.operation_store AS op
                WHERE updated_at <= now() - make_interval(mins => %s)
                  AND (result_submitted OR payload->>'verdict' = 'applied'
                       OR operation_id <> ALL(%s::uuid[]))
                  AND NOT EXISTS (SELECT FROM linked WHERE linked.id = op.operation_id::text)
                ORDER BY updated_at LIMIT 100 FOR UPDATE SKIP LOCKED
            )
            DELETE FROM runtime.operation_store AS op USING expired
            WHERE op.operation_id = expired.operation_id
              AND pg_try_advisory_xact_lock(
                  hashtextextended('operation:' || expired.operation_id::text, 0)
              )
            """.replace("{queue_refs}", queue_refs),
            (RUNTIME_RETENTION_MINUTES, active),
        )
        removed += rows.rowcount
        if rows.rowcount < 100:
            break
    return removed


class PersistentOperationStore:
    """Runtime의 PostgreSQL 연결 풀을 사용하되 실행권은 체크포인트와 별도로 보존한다."""

    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[AsyncConnection]:
        """DB 장애를 실행부가 이미 다루는 전송 오류로 바꾼다. 쓰기가 반영됐는지는 알 수 없다.

        그대로 두면 일정까지 옮긴 실행이 결과 없이 멈춘다. 연결뿐 아니라 읽기 전용 전환, 없는 표,
        빠진 권한도 같다. DB 주소가 들 수 있는 원문 대신 오류 종류만 기록한다. 작업이 다르다는
        ActionConflict는 DB 오류가 아니므로 그대로 나간다.
        """
        try:
            async with self.pool.connection() as conn:
                yield conn
        except DatabaseError as exc:
            logger.warning("실행권 저장소 확인 실패 (%s)", type(exc).__name__)
            raise ConnectionError("실행권 저장소를 확인하지 못했습니다.") from None

    async def setup(self) -> None:
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('runtime.operation_store', 0))"
            )
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime.operation_store (
                    operation_id uuid PRIMARY KEY,
                    user_id uuid NOT NULL,
                    assistant_id uuid NOT NULL,
                    account_id uuid,
                    digest_version smallint NOT NULL,
                    action_digest bytea NOT NULL,
                    claim_id uuid NOT NULL,
                    result_submitted boolean NOT NULL DEFAULT false,
                    state text NOT NULL DEFAULT 'in_progress'
                        CHECK (state IN ('in_progress', 'result', 'verification')),
                    payload jsonb,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    CHECK ((state = 'in_progress') = (payload IS NULL))
                )
            """)

    async def try_claim(self, action: Action) -> ExecutionClaim | StoredOperation:
        async with self._connection() as conn, conn.transaction():
            return await self.try_claim_in_tx(conn, action)

    @staticmethod
    async def has_claim_in_tx(conn: AsyncConnection, operation_id: UUID, expected: bytes) -> bool:
        """원 거래가 닫힌 뒤 일치 여부만 대조한다. 권한이나 결과 본문은 반환하지 않는다."""
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise RuntimeError("active write transaction required")
        await _lock_operation(conn, operation_id)
        async with conn.cursor(row_factory=tuple_row) as cur:
            await cur.execute(
                "SELECT digest_version,action_digest FROM runtime.operation_store WHERE operation_id=%s FOR UPDATE",
                (operation_id,),
            )
            row = await cur.fetchone()
        if row and row != (1, expected):
            raise ActionConflict("다른 실행 내용입니다.")
        return row is not None

    @staticmethod
    async def try_claim_in_tx(
        conn: AsyncConnection, action: Action
    ) -> ExecutionClaim | StoredOperation:
        """호출자의 쓰기 거래에 참여한다. 커밋 성공 확인 전에는 전송할 수 없다."""
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise RuntimeError("active write transaction required")
        claim = ExecutionClaim(operation_id=action.operation_id, claim_id=uuid4())
        scope = action.scope
        # 아직 행이 없는 최초 선점과 원본 검증도 같은 순서로 처리한다.
        await _lock_operation(conn, action.operation_id)
        cur = await conn.execute(
            """
            INSERT INTO runtime.operation_store
                (operation_id, user_id, assistant_id, account_id, digest_version,
                 action_digest, claim_id)
            VALUES (%s, %s, %s, %s, 1, %s, %s)
            ON CONFLICT (operation_id) DO NOTHING RETURNING operation_id
            """,
            (
                action.operation_id,
                scope.user_id,
                scope.assistant_id,
                scope.account_id,
                _digest(action),
                claim.claim_id,
            ),
        )
        if await cur.fetchone():
            _owners.add(claim)
            return claim
        # 동시 삽입이 커밋된 뒤의 상태를 보려면 별도 문장으로 읽어야 한다.
        saved = await _read(conn, action)
        if saved is None:
            raise ActionConflict("이미 선점한 작업을 확인할 수 없습니다.")
        return saved

    async def lookup(self, action: Action) -> StoredOperation | None:
        async with self._connection() as conn:
            return await _read(conn, action)

    async def lookup_choice(
        self, first: Action, *alternatives: Action
    ) -> tuple[Action, StoredOperation] | None:
        """작업 ID가 같은 선택지 중 실제로 저장된 한 건만 대조한다."""
        if any(a.operation_id != first.operation_id for a in alternatives):
            raise ValueError("서로 다른 작업의 선택지입니다.")
        async with self._connection() as conn:
            row = await _row(conn, first)
        if not row:
            return None
        for candidate in (first, *alternatives):
            try:
                return candidate, _decode(row, candidate)
            except ActionConflict:
                continue
        raise ResourceReadError("incomplete")

    async def record_result(self, claim: ExecutionClaim, result: ToolResult) -> None:
        if claim.operation_id != result.operation_id:
            raise ActionConflict("다른 작업의 실행 결과입니다.")
        # 미확정 제출은 이미 읽은 원본 근거를 덮지 않고 제출권만 소진한다.
        unknown = result.outcome == ToolOutcome.UNKNOWN
        async with self._connection() as conn:
            cur = await conn.execute(
                """
                UPDATE runtime.operation_store
                SET result_submitted = true, updated_at = clock_timestamp(),
                    state = CASE WHEN state = 'verification' AND %s THEN state ELSE 'result' END,
                    payload = CASE WHEN state = 'verification' AND %s THEN payload ELSE %s END
                WHERE operation_id = %s AND claim_id = %s AND NOT result_submitted
                  AND (state = 'in_progress'
                       OR (state = 'verification' AND payload->>'verdict' <> 'applied'))
                """,
                (
                    unknown,
                    unknown,
                    Jsonb(result.model_dump(mode="json", exclude_defaults=True)),
                    claim.operation_id,
                    claim.claim_id,
                ),
            )
            if not cur.rowcount:
                raise ActionConflict("유효한 실행권이 없습니다.")

    async def record_verification(self, action: Action, verification: Verification) -> None:
        if action.operation_id != verification.operation_id:
            raise ActionConflict("다른 작업의 검증 결과입니다.")
        async with self._connection() as conn, conn.transaction():
            await _lock_operation(conn, action.operation_id)
            saved = await _read(conn, action, lock=True)
            if saved is None:
                raise ActionConflict("검증할 작업이 없습니다.")
            if isinstance(saved, ToolResult) and saved.outcome != ToolOutcome.UNKNOWN:
                raise ActionConflict("이미 결과가 확정됐습니다.")
            if isinstance(saved, Verification):
                if saved.verdict == Verdict.APPLIED:
                    raise ActionConflict("이미 반영이 확인됐습니다.")
                # Python에서는 True == 1이지만 두 JSON 근거는 다르다.
                if saved == verification and json.dumps(
                    saved.evidence, sort_keys=True
                ) == json.dumps(verification.evidence, sort_keys=True):
                    return
                if verification.checked_at <= saved.checked_at:
                    raise ActionConflict("더 오래되거나 같은 시각의 상충하는 관찰입니다.")
            await conn.execute(
                """UPDATE runtime.operation_store
                   SET state = 'verification', payload = %s, updated_at = clock_timestamp()
                   WHERE operation_id = %s""",
                (
                    Jsonb(verification.model_dump(mode="json", exclude_defaults=True)),
                    action.operation_id,
                ),
            )
