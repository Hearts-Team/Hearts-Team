"""소유 범위와 사용자가 지정한 목표 버전에만 적용하는 서버 명령."""

from uuid import UUID

from pydantic import Field

from app.contracts import Scope
from app.contracts.interfaces import ActionConflict
from app.memory.idempotency import PersistentOperationStore

from .commands import Effect, Producer, Record, Rejected
from .store import Commands, Receipt, capacity, create_run, one, owner, stop_run


class Target(Record):
    run_id: UUID
    goal_version: int = Field(ge=1)


class Stopped(Target):
    stopped: bool
    seq: int


async def cancel(
    queue: Commands, scope: Scope, request_id: UUID, targets: tuple[Target, ...]
) -> tuple[Stopped, ...]:
    """한 거래 안에서 고정 목록 전체를 검사한 뒤 중지한다. 종료와 실제 정리는 별개다."""
    if (
        not isinstance(request_id, UUID)
        or not 1 <= len(targets) <= 100
        or not all(isinstance(t, Target) for t in targets)
    ):
        raise Rejected(422, "INVALID_TARGETS")
    versions = {t.run_id: t.goal_version for t in targets}
    if len(versions) != len(targets):
        raise Rejected(422, "INVALID_TARGETS")
    async with queue._request("CANCEL_UNCONFIRMED") as cur:
        await cur.execute("SELECT pg_advisory_xact_lock(132016,hashtext(%s))", (str(request_id),))
        await cur.execute(
            """
            SELECT run_id,goal_version,state,revision FROM runtime.rt_run r
            JOIN runtime.rt_task t USING(task_id) WHERE run_id=ANY(%s) AND owner=%s
            ORDER BY run_id FOR UPDATE OF r""",
            (list(versions), owner(scope)),
        )
        rows = await cur.fetchall()
        if len(rows) != len(targets):
            raise Rejected(404, "NOT_FOUND")
        if any(r["goal_version"] != versions[r["run_id"]] for r in rows):
            raise Rejected(409, "STALE_GOAL")
        await cur.execute(
            """
            SELECT total,run_id,goal_version,stopped,seq FROM runtime.rt_cancel
            WHERE owner=%s AND request_id=%s ORDER BY run_id""",
            (owner(scope), request_id),
        )
        saved = await cur.fetchall()
        if saved:
            if (
                saved[0]["total"] != len(saved)
                or {r["run_id"]: r["goal_version"] for r in saved} != versions
            ):
                raise Rejected(409, "KEY_CONFLICT")
            return tuple(Stopped(**{k: r[k] for k in Stopped.model_fields}) for r in saved)
        results = []
        for row in rows:
            rid = row["run_id"]
            stopped = row["state"] != "ended"
            seq = await stop_run(cur, rid, "cancelled") if stopped else row["revision"]
            await cur.execute(
                "INSERT INTO runtime.rt_cancel VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (owner(scope), request_id, rid, versions[rid], len(rows), stopped, seq),
            )
            results.append(
                Stopped(run_id=rid, goal_version=versions[rid], stopped=stopped, seq=seq)
            )
        return tuple(results)


async def effects(queue: Commands, scope: Scope, run_id: UUID):
    async with queue._request() as cur:
        run = await one(
            cur,
            """SELECT operation_id,handler,producer FROM runtime.rt_run
            JOIN runtime.rt_task USING(task_id) WHERE run_id=%s AND owner=%s""",
            (run_id, owner(scope)),
        )
        if not run:
            raise Rejected(404, "NOT_FOUND")
        await cur.execute(
            "SELECT target,proof,state FROM runtime.rt_effect WHERE run_id=%s ORDER BY target",
            (run_id,),
        )
        rows = await cur.fetchall()
        for row in rows:
            queue.registry.lookup(run["handler"]).require(
                scope, Producer(run["producer"]), "proof", row["proof"]
            )
        return run["operation_id"], tuple(Effect(**row) for row in rows)


async def revise(
    queue: Commands, scope: Scope, run_id: UUID, request_id: UUID, input_id: UUID
) -> Receipt:
    """교체할 수 있는 현재 목표 하나에만 새 입력을 적용한다."""
    return await _follow(queue, scope, run_id, request_id, "revision", input_id)


async def retry(
    queue: Commands, scope: Scope, run_id: UUID, request_id: UUID, operation_id: UUID
) -> Receipt:
    """신규 입력과 대상을 처리기가 확정한다. 변경·승인은 승계하지 않는다."""
    return await _follow(queue, scope, run_id, request_id, "retry", operation_id)


async def _unclaimed_change(cur, run):
    """Run 잠금 뒤 원 승인과 Memory가 모두 미시작을 확인한 경우만 교체한다."""
    approval = await one(
        cur,
        """SELECT action_digest FROM runtime.rt_wait
        WHERE run_id=%s AND next_job=%s AND operation_id=%s AND reason='approval'
          AND consumed='approve' AND approved_at IS NOT NULL AND started_by IS NULL
        FOR UPDATE""",
        (run["run_id"], run["job_id"], run["operation_id"]),
    )
    if not approval or not approval["action_digest"]:
        return False
    try:
        claimed = await PersistentOperationStore.has_claim_in_tx(
            cur.connection, run["operation_id"], approval["action_digest"]
        )
    except ActionConflict:
        return False
    return claimed is False


async def _follow(queue, scope, run_id, request_id, kind, reference):
    if not isinstance(request_id, UUID) or not isinstance(reference, UUID):
        raise Rejected(422, "INVALID_KEY")
    async with queue._request("FOLLOW_UNCONFIRMED") as cur:
        await cur.execute("SELECT name FROM runtime.rt_policy WHERE name='submit' FOR UPDATE")
        run = await one(
            cur,
            """SELECT r.*,t.request,t.handler,t.producer,t.source_key
            FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
            WHERE run_id=%s AND owner=%s FOR UPDATE OF r""",
            (run_id, owner(scope)),
        )
        if not run:
            raise Rejected(404, "NOT_FOUND")
        old = await one(
            cur,
            """SELECT f.*,r.task_id,t.handler FROM runtime.rt_follow f
            JOIN runtime.rt_run r ON r.run_id=f.child JOIN runtime.rt_task t USING(task_id)
            WHERE f.owner=%s AND f.request_id=%s""",
            (owner(scope), request_id),
        )
        if old:
            if (old["parent"], old["kind"], old["reference"]) != (run_id, kind, reference):
                raise Rejected(409, "KEY_CONFLICT")
            return Receipt(
                run_id=old["child"], task_id=old["task_id"], handler=old["handler"], seq=1
            )
        producer = Producer(run["producer"])
        if producer == Producer.READ or await one(
            cur,
            """SELECT 1 FROM runtime.rt_follow
                WHERE parent=%s OR (child=%s AND kind='retry' AND %s='revision')""",
            (run_id, run_id, kind),
        ):
            raise Rejected(409, "FOLLOW_DENIED")
        spec = queue.registry.lookup(run["handler"])
        body = run["request"]
        # 최초 진입 시한은 진입 전 목표 교체에만 이어진다. 대기·승인 시한은 별개다.
        if await one(
            cur,
            "SELECT 1 FROM runtime.rt_ticket WHERE run_id=%s AND entry_id IS NOT NULL",
            (run_id,),
        ):
            body = {**body, "start_before": None}
        elif await one(
            cur, "SELECT 1 WHERE %s::timestamptz<=clock_timestamp()", (body["start_before"],)
        ):
            raise Rejected(409, "EXPIRED")
        if kind == "revision":
            if str(reference) == body["input_id"]:
                raise Rejected(422, "SAME_GOAL")
            if (
                run["state"] == "ended"
                or run["kind"] == "verify"
                or (run["kind"] == "change" and not await _unclaimed_change(cur, run))
                or await one(
                    cur,
                    """SELECT 1 FROM runtime.rt_wait WHERE run_id=%s AND
                    (started_by IS NOT NULL OR (consumed IS NULL AND expires_at<=clock_timestamp())
                     OR (next_job=%s AND consumed='approve' AND (approved_at IS NULL OR expires_at<=clock_timestamp())))
                    UNION ALL SELECT 1 FROM runtime.rt_external WHERE run_id=%s""",
                    (run_id, run["job_id"], run_id),
                )
            ):
                raise Rejected(409, "GOAL_LOCKED")
            input_id = reference
            await stop_run(cur, run_id, "superseded")
        else:
            if (
                run["outcome"] not in ("partial_failed", "failed")
                or reference != run["operation_id"]
                or not spec.retry_input
                or run["retried"]
            ):
                raise Rejected(409, "RETRY_DENIED")
            await cur.execute(
                """SELECT target,state,proof FROM runtime.rt_effect
                WHERE run_id=%s AND operation_id=%s ORDER BY target""",
                (run_id, reference),
            )
            rows = await cur.fetchall()
            targets = tuple(r["target"] for r in rows if r["state"] == "not_sent")
            if not targets or any(r["state"] == "unknown" for r in rows):
                raise Rejected(409, "RETRY_DENIED")
            for fact in rows:
                spec.require(scope, producer, "proof", fact["proof"])
            input_id = spec.retry_input(scope, reference, targets)
            await capacity(cur, scope, producer != Producer.DIRECT)
            # 자식 Run을 먼저 수거해도 원 작업의 재요청을 다시 열지 않는다.
            await cur.execute("UPDATE runtime.rt_run SET retried=true WHERE run_id=%s", (run_id,))
        spec.require(scope, producer, "input", input_id)
        key = f"{kind}/{request_id}"
        if producer == Producer.SCHEDULE:
            schedule = UUID(run["source_key"].split("/")[0])
            spec.require(scope, producer, "schedule", schedule)
            key = f"{schedule}/{key}"
        receipt = await create_run(
            cur,
            scope,
            producer,
            key,
            {**body, "input_id": str(input_id)},
            spec.key,
            run["ready_at"],
            origin=run["origin"] or run_id,
            goal_version=run["goal_version"] + 1,
        )
        await cur.execute(
            """INSERT INTO runtime.rt_follow(parent,child,kind,owner,request_id,reference)
            VALUES (%s,%s,%s,%s,%s,%s)""",
            (run_id, receipt.run_id, kind, owner(scope), request_id, reference),
        )
        return receipt
