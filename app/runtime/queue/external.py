"""전화 서버가 검증한 원 명령과 영수증을 대조한다. 이 경로에는 발신 권한이 없다."""

from datetime import timedelta
from typing import Literal
from uuid import UUID

from app.contracts.task import Scope

from .commands import External, Producer, Record, Rejected, Ticket
from .store import advance, emit, notify, one, owner, stop_run


class Signal(Record):
    """인증된 전화 서비스가 해당 회선·세대에 대해 확인한 증거만 받는다."""

    event_id: UUID
    call_id: UUID
    operation_id: UUID
    generation: int
    receipt_id: UUID
    value: Literal[
        "COMPLETED",
        "NO_ANSWER",
        "BUSY",
        "REJECTED",
        "CANCELED",
        "FAILED",
        "NOT_DIALED",
        "CONFIRMED",
        "ANSWERED",
        "DECLINED",
        "ALTERNATIVE",
        "NEEDS_USER",
        "UNKNOWN",
    ]


# NOT_DIALED는 단순 미관측이 아니라 원 시도의 미발신 및 지연 발신 불가가 모두 입증된 경우다.
CLOSED = {"COMPLETED", "NO_ANSWER", "BUSY", "REJECTED", "CANCELED", "FAILED", "NOT_DIALED"}
REPORT = {
    "CONFIRMED": "verify",
    "ANSWERED": "verify",
    "DECLINED": "failed",
    "ALTERNATIVE": "partial",
    "NEEDS_USER": "partial",
    "UNKNOWN": "executed_unknown",
}


async def prepare(cur, ticket: Ticket, call_id: UUID):
    """사용 확정과 같은 거래에 원 통화 회차 및 승인 시점 기준의 절대 기한을 고정한다."""
    await cur.execute(
        """
        INSERT INTO runtime.rt_external(
            call_id,run_id,operation_id,dispatch_generation,deadline,retain_until,wake_at)
        SELECT s.call_id,w.run_id,s.operation_id,%s,w.approved_at+interval '5 minutes',
               w.approved_at+interval '2 hours',w.approved_at+interval '5 minutes'
        FROM runtime.rt_resource s JOIN runtime.rt_wait w ON w.next_job=%s
        WHERE w.run_id=%s AND w.consumed='approve' AND w.tool='phone'
        AND s.started AND s.tool='phone' AND s.call_id=%s AND s.claim_id=%s
        AND w.operation_id=s.operation_id AND w.started_by=s.claim_id
        AND w.expires_at>clock_timestamp()
        AND clock_timestamp()<w.approved_at+interval '5 minutes'
        """,
        (ticket.generation, ticket.job_id, ticket.run_id, call_id, ticket.claim_id),
    )
    if not cur.rowcount:
        raise Rejected(409, "TOOL_EXPIRED")


async def bind(cur, run, ticket: Ticket, result: External):
    """settle에서 Run과 티켓을 잠근 뒤 호출한다. 최초 조회 복구도 원 회선만 인계한다."""
    if ticket.kind not in ("change", "verify"):
        raise Rejected(403, "EXTERNAL_DENIED")
    await cur.execute(
        "SELECT pg_advisory_xact_lock(132017,hashtext(%s))", (str(result.receipt_id),)
    )
    row = await one(
        cur,
        """
        UPDATE runtime.rt_external SET receipt_id=%s,bound_generation=%s
        WHERE call_id=%s AND run_id=%s AND operation_id=%s
        AND receipt_id IS NULL AND consumed IS NULL
        AND NOT EXISTS (SELECT FROM runtime.rt_external WHERE receipt_id=%s)
        AND ((%s='change' AND dispatch_generation=%s) OR (%s='verify' AND dispatch_generation<%s))
        RETURNING *
        """,
        (
            result.receipt_id,
            ticket.generation,
            result.call_id,
            ticket.run_id,
            run["operation_id"],
            result.receipt_id,
            ticket.kind,
            ticket.generation,
            ticket.kind,
            ticket.generation,
        ),
    )
    if not row:
        raise Rejected(409, "EXTERNAL_MISMATCH")
    now = (await one(cur, "SELECT clock_timestamp() AS stamp"))["stamp"]
    if now >= min(row["deadline"], row["retain_until"]):
        await stop_run(cur, ticket.run_id, "unknown")
    else:
        await cur.execute(
            """
            UPDATE runtime.rt_run SET state='waiting',job_id=NULL,kind=NULL,lane=NULL,
                ready_at=NULL,start_before=NULL,tool=NULL,checkpoint_id=%s WHERE run_id=%s
            """,
            (result.checkpoint_id, ticket.run_id),
        )
        await emit(cur, ticket.run_id, "external")
    await _reconcile(cur, result.call_id)


async def receive(queue, scope: Scope, signal: Signal):
    """서버 간 수신 전용. 커밋 응답 유실 시 같은 사건으로만 재시도한다."""
    async with queue._request("SIGNAL_UNCONFIRMED") as cur:
        # 대기 인계·취소·타이머와 같은 Run에서 직렬화하고 잠금 후 영수증을 다시 읽는다.
        run = await one(
            cur,
            """
            SELECT r.run_id FROM runtime.rt_external e JOIN runtime.rt_run r USING(run_id)
            JOIN runtime.rt_task t USING(task_id)
            WHERE e.call_id=%s AND e.operation_id=%s AND e.dispatch_generation=%s
            AND t.owner=%s FOR UPDATE OF r
            """,
            (signal.call_id, signal.operation_id, signal.generation, owner(scope)),
        )
        if not run:
            raise Rejected(404, "NOT_FOUND")
        row = await one(
            cur,
            """
            SELECT *,retain_until<=clock_timestamp() AS expired
            FROM runtime.rt_external WHERE call_id=%s FOR UPDATE
            """,
            (signal.call_id,),
        )
        if row["expired"] and signal.value not in CLOSED:
            raise Rejected(409, "EXPIRED")
        if row["receipt_id"] and row["receipt_id"] != signal.receipt_id:
            raise Rejected(409, "RECEIPT_MISMATCH")
        status = "stored"
        inserted = await one(
            cur,
            """
            INSERT INTO runtime.rt_signal(event_id,call_id,receipt_id,value) VALUES (%s,%s,%s,%s)
            ON CONFLICT(event_id) DO NOTHING RETURNING event_id
            """,
            (signal.event_id, signal.call_id, signal.receipt_id, signal.value),
        )
        if not inserted:
            old = await one(
                cur, "SELECT * FROM runtime.rt_signal WHERE event_id=%s", (signal.event_id,)
            )
            if not old or old["call_id"] != signal.call_id:
                raise Rejected(409, "KEY_CONFLICT")
            if old["receipt_id"] == signal.receipt_id and old["value"] == signal.value:
                return "conflict" if old["conflict"] else "duplicate"
            await cur.execute(
                "UPDATE runtime.rt_signal SET conflict=true WHERE event_id=%s", (signal.event_id,)
            )
            status = "conflict"
        if row["receipt_id"]:
            await _reconcile(cur, signal.call_id)
    return status


async def evidence(queue, scope: Scope, operation_id: UUID):
    """원 명령의 대조용 참조다. 통화 보고만으로 예약 성공을 보장하지 않는다."""
    async with queue._request() as cur:
        return await one(
            cur,
            """
            SELECT e.call_id,e.receipt_id,e.dispatch_generation,e.consumed,e.conflict,
                CASE WHEN NOT e.conflict AND e.consumed='verify' THEN (
                    SELECT event_id FROM runtime.rt_signal
                    WHERE call_id=e.call_id AND receipt_id=e.receipt_id
                    AND value IN ('ANSWERED','CONFIRMED') AND NOT conflict
                    ORDER BY received_at,event_id LIMIT 1
                ) END AS report_id
            FROM runtime.rt_external e JOIN runtime.rt_resource s USING(call_id)
            WHERE e.operation_id=%s AND s.owner=%s AND e.retain_until>clock_timestamp()
            """,
            (operation_id, owner(scope)),
        )


def _decision(row, now, end, report):
    """최초 수신 시각으로 대조한다. 완료 보고의 5초 유예가 전체 마감을 연장하지 않는다."""
    deadline = row["deadline"]
    if now >= row["retain_until"]:
        return "expired", None
    if row["conflict"]:
        return "executed_unknown", None
    if not end or end["received_at"] >= deadline:
        return ("executed_unknown", None) if now >= deadline else (None, deadline)
    if end["value"] in {"FAILED", "CANCELED"}:
        # 접수한 통화가 끊기기 전에 상대가 이미 처리했을 수 있다.
        return "executed_unknown", None
    if end["value"] != "COMPLETED":
        return ("executed_unknown" if report else "failed"), None
    cutoff = min(deadline, end["received_at"] + timedelta(seconds=5))
    if report and report["received_at"] < cutoff:
        return REPORT[report["value"]], None
    return ("executed_unknown", None) if now >= cutoff else (None, cutoff)


async def _reconcile(cur, call_id):
    """호출자가 원 Run을 잠근 상태다. 수신·인계·기한 경합 중 같은 전이 하나만 남긴다."""
    row = await one(
        cur,
        """
        SELECT e.*,r.state,r.kind,r.generation,r.job_id,r.checkpoint_id,r.value_id,t.producer,
               r.operation_id AS current_operation,clock_timestamp() AS stamp
        FROM runtime.rt_external e JOIN runtime.rt_run r USING(run_id)
        JOIN runtime.rt_task t USING(task_id) WHERE e.call_id=%s
        """,
        (call_id,),
    )
    now = row["stamp"]
    if not row["receipt_id"]:
        if (
            not row["consumed"]
            and now >= row["deadline"]
            and row["current_operation"] == row["operation_id"]
            and row["kind"] in ("change", "verify")
        ):
            await stop_run(cur, row["run_id"], "unknown")
        return
    await cur.execute(
        """
        SELECT DISTINCT ON (value) value,event_id,received_at,
               bool_or(conflict) OVER (PARTITION BY value) AS conflict
        FROM runtime.rt_signal WHERE call_id=%s AND receipt_id=%s
        ORDER BY value,received_at,event_id
        """,
        (call_id, row["receipt_id"]),
    )
    facts = await cur.fetchall()
    ends = [s for s in facts if s["value"] in CLOSED]
    reports = [s for s in facts if s["value"] in REPORT]
    conflict = len(ends) > 1 or len(reports) > 1 or any(s["conflict"] for s in facts)

    # 회선 정리는 원 업무의 종료·취소 이후에도 허용한다. 수신 내용으로 다른 회선을 고르지 않는다.
    end = ends[0] if len(ends) == 1 and not ends[0]["conflict"] else None
    if end and end["value"] == "NOT_DIALED" and reports:
        # 통화 결과와 미발신 증거가 충돌하면 별도 종료 확인 전까지 회선을 유지한다.
        conflict = True
        end = None
    if end:
        await cur.execute(
            """
            UPDATE runtime.rt_resource SET closed_at=clock_timestamp(),proof_id=%s
            WHERE call_id=%s AND operation_id=%s AND started AND tool='phone' AND closed_at IS NULL
              AND NOT EXISTS (SELECT FROM runtime.rt_resource WHERE proof_id=%s)
            """,
            (end["event_id"], call_id, row["operation_id"], end["event_id"]),
        )
        if cur.rowcount:
            await notify(cur)
        elif not await one(
            cur,
            "SELECT 1 FROM runtime.rt_resource WHERE call_id=%s AND closed_at IS NOT NULL",
            (call_id,),
        ):
            # 다른 호출에서 이미 사용된 종료 증거다.
            conflict = True
    if conflict:
        row["conflict"] = True
        await cur.execute(
            "UPDATE runtime.rt_external SET conflict=true WHERE call_id=%s", (call_id,)
        )
        if row["next_job"] and row["next_job"] == row["job_id"]:
            await stop_run(cur, row["run_id"], "executed_unknown")
    if (
        row["consumed"]
        or row["state"] != "waiting"
        or row["current_operation"] != row["operation_id"]
        or row["generation"] != row["bound_generation"]
    ):
        return
    result, wake = _decision(row, now, end, reports[0] if reports else None)
    if not result:
        await cur.execute(
            "UPDATE runtime.rt_external SET wake_at=LEAST(%s,retain_until) WHERE call_id=%s",
            (wake, call_id),
        )
    elif result == "verify":
        job = await advance(
            cur,
            row["run_id"],
            "verify",
            "user" if row["producer"] == Producer.DIRECT else "background",
            checkpoint_id=row["checkpoint_id"],
            operation_id=row["operation_id"],
            value_id=row["value_id"],
            start_before=row["retain_until"],
        )
        await cur.execute(
            "UPDATE runtime.rt_external SET consumed='verify',next_job=%s WHERE call_id=%s",
            (job, call_id),
        )
        await emit(cur, row["run_id"], "external_ready")
    else:
        await stop_run(cur, row["run_id"], result)


async def sweep(cur):
    await cur.execute("""
        SELECT e.call_id FROM runtime.rt_external e JOIN runtime.rt_run r USING(run_id)
        WHERE e.consumed IS NULL AND e.wake_at<=statement_timestamp()
        ORDER BY e.wake_at,e.call_id LIMIT 100 FOR UPDATE OF r SKIP LOCKED
        """)
    for row in await cur.fetchall():
        await _reconcile(cur, row["call_id"])
