"""도구 사용 허용과 종료 확인. 발신과 정리 증거의 인증은 기능 서버가 맡는다."""

from datetime import datetime
from uuid import UUID

import psycopg

from app.contracts.interfaces import ActionConflict, ExecutionClaim
from app.contracts.task import Scope
from app.memory.idempotency import PersistentOperationStore, action_digest

from . import external
from .commands import Rejected, Ticket, Tool
from .jobs import JobQueue, current, locked, policy, ticket_of
from .store import notify, one, owner


async def _start(queue, cur, run, row, ticket):
    """같은 거래에서 승인 소비와 Memory 첫 실행권을 묶는다. 조회로 복원하지 않는다."""
    approval = await one(
        cur,
        """
        SELECT * FROM runtime.rt_wait WHERE run_id=%s AND next_job=%s AND operation_id=%s
          AND reason='approval' AND consumed='approve' AND choices=ARRAY[%s]::uuid[]
          AND expires_at=%s AND tool IS NOT DISTINCT FROM %s AND approved_at IS NOT NULL
        FOR UPDATE
        """,
        (
            ticket.run_id,
            ticket.job_id,
            run["operation_id"],
            run["value_id"],
            run["start_before"],
            run["tool"],
        ),
    )
    if not approval or approval["started_by"]:
        raise Rejected(409, "CHANGE_UNAVAILABLE")
    spec, work, _ = queue._load(run, ticket)
    if not spec.action:
        raise Rejected(403, "ACTION_REQUIRED")
    action = spec.action(work.scope, work.task_id, work.operation_id, work.value_id)
    if action_digest(action) != approval["action_digest"]:
        raise Rejected(409, "ACTION_CHANGED")
    try:
        claim = await PersistentOperationStore.try_claim_in_tx(cur.connection, action)
    except ActionConflict:
        raise Rejected(409, "ACTION_CHANGED") from None
    if not isinstance(claim, ExecutionClaim):
        raise Rejected(409, "CHANGE_UNAVAILABLE")
    # Memory 잠금을 기다리는 동안 권한과 시한이 바뀌었을 수 있다.
    queue._load(run, ticket)
    if (
        action_digest(spec.action(work.scope, work.task_id, work.operation_id, work.value_id))
        != approval["action_digest"]
    ):
        raise Rejected(409, "ACTION_CHANGED")
    await cur.execute(
        """
        UPDATE runtime.rt_wait SET started_by=%s, started_at=clock_timestamp(),
            allowed_until=LEAST(expires_at,%s,CASE WHEN tool='phone' THEN approved_at+interval '5 minutes' END)
        WHERE wait_id=%s AND started_by IS NULL AND expires_at>clock_timestamp()
          AND %s>clock_timestamp() AND (tool IS DISTINCT FROM 'phone'
            OR approved_at+interval '5 minutes'>clock_timestamp())
        """,
        (ticket.claim_id, row["lease_until"], approval["wait_id"], row["lease_until"]),
    )
    if not cur.rowcount:
        raise Rejected(409, "EXPIRED")
    return claim


async def _confirm_start(queue, ticket):
    # 첫 시작 커밋 이후의 오류는 변경 실패로 단정하지 않는다.
    try:
        await queue.check(ticket)
    except (psycopg.Error, Rejected):
        raise Rejected(503, "START_UNCONFIRMED") from None


async def start_change(queue: JobQueue, ticket: Ticket) -> ExecutionClaim:
    """도구 자리 없는 변경. 원 전송부만 성공 응답을 받은 직후 한 번 사용한다."""
    async with queue._request("START_UNCONFIRMED") as cur:
        run, row = await locked(cur, ticket)
        if not current(run, row) or not row["entry_id"]:
            raise Rejected(409, "STALE_TICKET")
        if ticket.kind != "change" or run["tool"]:
            raise Rejected(403, "CHANGE_DENIED")
        claim = await _start(queue, cur, run, row, ticket)
    # 커밋 대기가 길어졌을 수 있다. 첫 허용의 시한은 갱신하지 않는다.
    await _confirm_start(queue, ticket)
    return claim


async def start_tool(queue: JobQueue, ticket: Ticket, *, on_claim=None) -> UUID:
    """선점한 세대에 한 번만 허용한다. 응답 유실 시 재허용하지 않는다."""
    async with queue._request("TOOL_UNCONFIRMED") as cur:
        run, row = await locked(cur, ticket)
        if not current(run, row) or not row["entry_id"]:
            raise Rejected(409, "STALE_TICKET")
        if not run["tool"] or ticket.kind == "verify":
            raise Rejected(403, "TOOL_DENIED")
        if run["tool"] == Tool.PHONE and (ticket.kind != "change" or not run["checkpoint_id"]):
            raise Rejected(403, "UNAPPROVED_TOOL")

        # Run과 티켓을 먼저 잠근다. 자리를 잠근 뒤 참조 권한과 DB 시각을 다시 확인한다.
        slot = await one(
            cur,
            """
            SELECT call_id,owner,tool FROM runtime.rt_resource
            WHERE claim_id=%s AND NOT started AND closed_at IS NULL
            FOR UPDATE
            """,
            (ticket.claim_id,),
        )
        if not slot or slot["owner"] != run["owner"] or slot["tool"] != run["tool"]:
            raise Rejected(409, "TOOL_UNAVAILABLE")
        _, work, _ = queue._load(run, ticket)
        claim = await _start(queue, cur, run, row, ticket) if ticket.kind == "change" else None
        operation = work.operation_id
        await cur.execute(
            """
            UPDATE runtime.rt_resource SET started=true,operation_id=%s
            WHERE call_id=%s AND %s > clock_timestamp()
              AND (%s::timestamptz IS NULL OR %s > clock_timestamp())
            """,
            (
                operation,
                slot["call_id"],
                row["lease_until"],
                run["start_before"],
                run["start_before"],
            ),
        )
        if not cur.rowcount:
            raise Rejected(409, "TOOL_EXPIRED")
        if work.tool == Tool.PHONE:
            await external.prepare(cur, ticket, slot["call_id"])
    # 커밋이 직접 확인된 호출에만 원 결과 제출권을 연결한다.
    if claim:
        await _confirm_start(queue, ticket)
        if on_claim:
            on_claim(claim)
    return slot["call_id"]


async def start_manual_phone(
    queue: JobQueue, scope: Scope, operation_id: UUID, expires_at: datetime
) -> UUID:
    """호출자는 수동 승인과 범위를 확인한다. 포화 시 승인 기한 내 같은 ID로 재시도한다."""
    if expires_at.utcoffset() is None:
        raise Rejected(422, "TIMEZONE_REQUIRED")
    async with queue._request("TOOL_UNCONFIRMED") as cur:
        # Agent 배정과 같은 잠금이다. 수동 통화는 Worker를 사용하지 않는다.
        await policy(cur)
        await reserve_phone(cur, scope, operation_id, expires_at)
    return operation_id


async def reserve_phone(
    cur, scope: Scope, operation_id: UUID, expires_at: datetime, *, claim_id: UUID | None = None
):
    """policy 잠금 아래 승인된 한 작업에 회선을 배정한다. 요청 처리와 같은 거래에서만 호출한다."""
    if await one(
        cur,
        """
        SELECT 1 FROM runtime.rt_resource WHERE operation_id=%s
        UNION ALL SELECT 1 FROM runtime.rt_run WHERE operation_id=%s
        """,
        (operation_id, operation_id),
    ):
        raise Rejected(409, "OPERATION_USED")
    count = await one(
        cur,
        """
        SELECT count(*) AS total, count(*) FILTER (WHERE owner->>'user_id'=%s) AS mine
        FROM runtime.rt_resource WHERE tool='phone' AND closed_at IS NULL
        """,
        (str(scope.user_id),),
    )
    if count["total"] >= 2 or count["mine"]:
        raise Rejected(503, "PHONE_FULL")
    await cur.execute(
        """
        INSERT INTO runtime.rt_resource(call_id,owner,tool,started,operation_id,claim_id)
        SELECT %s,%s,'phone',true,%s,%s WHERE %s > clock_timestamp()
        """,
        (operation_id, owner(scope), operation_id, claim_id, expires_at),
    )
    if not cur.rowcount:
        raise Rejected(409, "TOOL_EXPIRED")


async def finish_mock_lines(cur, *, call_id: UUID | None = None):
    """주기 정리와 배정은 잠긴 회선을 다음에 대조한다. 직접 조회·종료는 원 회선만 기다린다."""
    if call_id is None:
        # 회선 한 건의 잠금으로 공통 배정기나 배정 정책 잠금을 붙들지 않는다.
        # 건너뛴 미반납 회선은 reserve_phone의 한도에 계속 포함된다.
        await cur.execute(
            """SELECT r.call_id FROM runtime.rt_resource r
               JOIN runtime.rt_mock_line m USING(call_id)
               WHERE r.tool='phone' AND r.started AND r.closed_at IS NULL
                 AND m.end_at<=clock_timestamp() FOR NO KEY UPDATE OF r SKIP LOCKED"""
        )
        keys = [row["call_id"] for row in await cur.fetchall()]
        if not keys:
            return
    else:
        keys = [call_id]
    await cur.execute(
        """
        UPDATE runtime.rt_resource r SET closed_at=m.end_at,proof_id=gen_random_uuid()
        FROM runtime.rt_mock_line m
        WHERE r.call_id=ANY(%s) AND r.call_id=m.call_id AND r.tool='phone' AND r.started AND r.closed_at IS NULL
          AND m.end_at<=clock_timestamp()
        """,
        (keys,),
    )
    if cur.rowcount:
        await notify(cur)


async def close_tool(
    queue: JobQueue, scope: Scope, tool: Tool, call_id: UUID, proof_id: UUID
) -> bool:
    """인증된 서비스가 이 호출의 종료를 확인했을 때만 호출한다. 최초 반납만 True다."""
    if not isinstance(proof_id, UUID):
        raise Rejected(422, "INVALID_PROOF")
    async with queue._request("CLOSE_UNCONFIRMED") as cur:
        await policy(cur)
        await cur.execute(
            """
            UPDATE runtime.rt_resource SET proof_id=%s,closed_at=clock_timestamp()
            WHERE call_id=%s AND owner=%s AND tool=%s AND started AND closed_at IS NULL
              AND NOT EXISTS (SELECT FROM runtime.rt_resource WHERE proof_id=%s)
            """,
            (proof_id, call_id, owner(scope), tool, proof_id),
        )
        if not cur.rowcount:
            return False
        await notify(cur)
    return True


async def tool_status(queue: JobQueue, scope: Scope, ticket: Ticket):
    """원래 배정의 사용·정리만 대조한다. 이미 종료한 티켓에도 새 권한은 주지 않는다."""
    async with queue._request() as cur:
        row = await one(
            cur,
            """
            SELECT t.*,s.call_id,s.tool,s.started,s.closed_at,s.proof_id
            FROM runtime.rt_ticket t JOIN runtime.rt_resource s USING(claim_id)
            WHERE t.claim_id=%s AND s.owner=%s FOR UPDATE OF s
            """,
            (ticket.claim_id, owner(scope)),
        )
        if row and ticket_of(row) == ticket:
            return {
                key: row[key] for key in ("call_id", "tool", "started", "closed_at", "proof_id")
            }
        return None
