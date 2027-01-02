"""DB가 확인한 접수·결정과 공개 이벤트. 실행부를 호출하지 않는다."""

from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app.contracts.task import Scope
from app.memory.idempotency import PersistentOperationStore, action_digest

from . import receipts, views
from .commands import Decision, Producer, Record, Registry, Rejected, Request, Submissions


class Receipt(Record):
    run_id: UUID
    task_id: UUID
    handler: str
    seq: int


class Snapshot(Record):
    state: str
    revision: int
    wait_id: UUID | None
    reason: str | None
    choices: tuple[UUID, ...]
    outcome: str | None
    result_id: UUID | None
    goal_version: int = 1
    replaces: UUID | None = None
    replaced_by: UUID | None = None


def owner(scope: Scope):
    return Jsonb(scope.model_dump(mode="json"))


async def one(cur, sql, args=()):
    await cur.execute(sql, args)
    return await cur.fetchone()


async def notify(cur):
    await cur.execute("NOTIFY rt_queue")


def proposal(spec, scope, task_id, ref, operation):
    """카드를 만들 때 원 작업 ID를 고정한다. 실행권은 여기서 선점하지 않는다."""
    if not spec.change or not spec.action or not operation:
        raise Rejected(403, "ACTION_REQUIRED")
    action = spec.action(scope, task_id, operation, ref)
    if (action.scope, action.task_id, action.operation_id) != (scope, task_id, operation):
        raise Rejected(403, "CHANGE_DENIED")
    targets = sorted(spec.targets(scope, ref)) if spec.targets else []
    if spec.targets and not 1 <= len(targets) <= 100:
        raise Rejected(403, "CHANGE_DENIED")
    return action_digest(action), targets


def require_proposal(spec, scope, task_id, ref, wait):
    expected = proposal(spec, scope, task_id, ref, wait["operation_id"])
    if expected != (wait["action_digest"], wait["approved_targets"]):
        raise Rejected(409, "ACTION_CHANGED")


async def emit(cur, run_id, event, *, source=None):
    row = await one(
        cur,
        """
        UPDATE runtime.rt_run SET revision=revision+1 WHERE run_id=%s RETURNING revision,generation
        """,
        (run_id,),
    )
    key = f"queue:{event}:{source or row['generation']}"
    await cur.execute(
        "INSERT INTO runtime.rt_event(run_id,seq,event,event_key) VALUES (%s,%s,%s,%s)",
        (run_id, row["revision"], event, key),
    )
    await views.publish(cur, run_id, key, event)
    await notify(cur)
    return row["revision"]


async def stop_run(cur, run_id, outcome, result_id=None):
    await cur.execute(
        """
        UPDATE runtime.rt_run SET state='ended', job_id=NULL, kind=NULL, lane=NULL, resume_call_id=NULL,
            ready_at=NULL, start_before=NULL, tool=NULL, ended_at=clock_timestamp(),
            outcome=%s, result_id=%s WHERE run_id=%s
        """,
        (outcome, result_id, run_id),
    )
    await cur.execute(
        """
        UPDATE runtime.rt_wait SET consumed=%s WHERE run_id=%s AND consumed IS NULL
        """,
        (outcome, run_id),
    )
    await cur.execute(
        "UPDATE runtime.rt_external SET consumed=%s WHERE run_id=%s AND consumed IS NULL",
        (outcome, run_id),
    )
    if outcome in ("cancelled", "superseded"):
        await cur.execute("SELECT pg_notify('rt_stop',%s)", (str(run_id),))
    await cur.execute(
        "UPDATE runtime.rt_model_wait SET consumed=%s WHERE run_id=%s AND consumed IS NULL",
        (outcome, run_id),
    )
    # 미사용 예약을 닫고 사용한 건의 중지 전달 의무를 남긴다. 종료 증명은 별개다.
    await cur.execute(
        """UPDATE runtime.rt_feature SET cancelled=true
           WHERE run_id=%s AND NOT cancelled AND NOT consumed""",
        (run_id,),
    )
    return await emit(cur, run_id, outcome)


async def advance(
    cur,
    run_id,
    kind,
    lane,
    *,
    tool=None,
    checkpoint_id=None,
    value_id=None,
    operation_id=None,
    start_before=None,
    resume_call_id=None,
):
    job_id = uuid4()
    await cur.execute(
        """
        UPDATE runtime.rt_run SET state='ready', job_id=%s, kind=%s, lane=%s,
            ready_at=clock_timestamp(), start_before=%s, tool=%s,
            checkpoint_id=%s, value_id=%s, operation_id=%s, resume_call_id=%s WHERE run_id=%s
        """,
        (
            job_id,
            kind,
            lane,
            start_before,
            tool,
            checkpoint_id,
            value_id,
            operation_id,
            resume_call_id,
            run_id,
        ),
    )
    return job_id


async def capacity(cur, scope, background):
    counts = await one(
        cur,
        """
        SELECT count(*) AS total, count(*) FILTER (WHERE ready) AS ready,
               count(*) FILTER (WHERE bg) AS background,
               count(*) FILTER (WHERE ready AND bg) AS bg_ready,
               count(*) FILTER (WHERE mine) AS personal,
               count(*) FILTER (WHERE mine AND ready) AS personal_ready,
               count(*) FILTER (WHERE mine AND bg) AS personal_bg
        FROM (SELECT state='ready' AS ready, producer <> 'direct' AS bg, user_id=%s AS mine
              FROM runtime.rt_run JOIN runtime.rt_task USING(task_id) WHERE state <> 'ended') a
        """,
        (str(scope.user_id),),
    )
    if (
        counts["personal"] >= 12
        or counts["personal_ready"] >= 8
        or (background and counts["personal_bg"] >= 4)
    ):
        raise Rejected(429, "USER_LIMIT")
    if counts["total"] >= 128 or counts["ready"] >= 32:
        raise Rejected(503, "QUEUE_FULL")
    if background and (counts["background"] >= 64 or counts["bg_ready"] >= 16):
        raise Rejected(503, "BACKGROUND_FULL")


async def create_run(cur, scope, producer, key, body, handler, due, *, origin=None, goal_version=1):
    request = Request.model_validate(body)
    identity = (owner(scope), producer, key)
    task_id, run_id = uuid4(), uuid4()
    # 선행은 같은 범위의 기존 Task만 가능하다. 이후 관계를 수정하는 경로는 없다.
    parents = set(request.after)
    if parents:
        await cur.execute(
            """
            SELECT task_id FROM runtime.rt_task WHERE owner=%s AND task_id=ANY(%s)
            FOR KEY SHARE
            """,
            (owner(scope), list(parents)),
        )
        if len(await cur.fetchall()) != len(parents):
            raise Rejected(422, "INVALID_DEPENDENCY")
    await cur.execute(
        """
        INSERT INTO runtime.rt_task(task_id,owner,producer,source_key,request,handler)
        VALUES (%s,%s,%s,%s,%s,%s)
        """,
        (task_id, *identity, Jsonb(body), handler),
    )
    for parent in parents:
        await cur.execute("INSERT INTO runtime.rt_dependency VALUES (%s,%s)", (task_id, parent))
    await cur.execute(
        """
        INSERT INTO runtime.rt_run(run_id,task_id,state,job_id,kind,lane,ready_at,start_before,origin,goal_version)
        VALUES (%s,%s,'ready',%s,%s,%s,GREATEST(clock_timestamp(),%s::timestamptz),%s,%s,%s)
        """,
        (
            run_id,
            task_id,
            uuid4(),
            "read" if producer == Producer.READ else "think",
            "user" if producer == Producer.DIRECT else "background",
            due,
            request.start_before,
            origin,
            goal_version,
        ),
    )
    seq = await emit(cur, run_id, "accepted")
    return Receipt(run_id=run_id, task_id=task_id, handler=handler, seq=seq)


class Commands(Submissions):
    def __init__(self, pool: AsyncConnectionPool, registry: Registry):
        self.pool = pool
        self.registry = registry

    @asynccontextmanager
    async def transaction(self):
        async with self.pool.connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                yield cur

    @asynccontextmanager
    async def _request(self, reason="LOOKUP_UNAVAILABLE"):
        try:
            async with self.transaction() as cur:
                yield cur
        except (psycopg.Error, PoolTimeout):
            raise Rejected(503, reason) from None

    async def setup(self):
        await PersistentOperationStore(self.pool).setup()
        async with self.transaction() as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(132014,0)")
            for name in (
                "schema.sql",
                "external.sql",
                "views.sql",
                "receipts.sql",
                "model_wait.sql",
                "features.sql",
            ):
                for statement in Path(__file__).with_name(name).read_text().split(";"):
                    if statement.strip():
                        await cur.execute(statement)

    async def _submit(self, scope, producer, key, request: Request, due, *, intake=None, save=None):
        body = request.model_dump(mode="json")
        body["after"] = sorted(set(body["after"]))
        if request.start_before:
            body["start_before"] = request.start_before.astimezone(UTC).isoformat()
        identity = (owner(scope), producer, key)
        async with self._request("SUBMIT_UNCONFIRMED") as cur:
            await cur.execute("SELECT name FROM runtime.rt_policy WHERE name='submit' FOR UPDATE")
            spec = self.registry.current(request.name, producer)
            spec.require(scope, producer, "input", request.input_id)
            existing = await one(
                cur,
                """
                SELECT run_id,task_id,handler,request,producer
                FROM runtime.rt_task JOIN runtime.rt_run USING(task_id)
                WHERE owner=%s AND producer=%s AND source_key=%s
                """,
                identity,
            )
            if producer == Producer.DIRECT:
                admission = receipts.Admission(scope, "request", UUID(key), intake)
                await admission.check(cur, existing, request)
            if existing:
                if save is not None:
                    # 기존 접수에는 원 대기를 다시 소비하지 않는다. 원 거래를 조회해야 한다.
                    raise Rejected(409, "KEY_CONFLICT")
                receipts.require_current(self, scope, existing)
                if existing.pop("request") != body:
                    raise Rejected(409, "KEY_CONFLICT")
                existing.pop("producer")
                return Receipt(**existing, seq=1)
            await capacity(cur, scope, producer != Producer.DIRECT)

            async def submit():
                if (
                    intake
                    and request.start_before
                    and not await one(
                        cur, "SELECT 1 WHERE clock_timestamp()<%s", (request.start_before,)
                    )
                ):
                    raise Rejected(409, "STALE_TARGET")
                return await create_run(cur, scope, producer, key, body, spec.key, due)

            if producer != Producer.DIRECT:
                return await submit()
            result = await admission.apply(cur, submit)
            if save is not None and isinstance(result, Receipt):
                # 서버가 검증한 대기 입력만 같은 거래로 확정한다. 이 안에서 외부 호출은 하지 않는다.
                await save(cur, result.run_id)
        if isinstance(result, Rejected):
            raise result
        return result

    async def snapshot(self, scope: Scope, run_id: UUID):
        async with self._request() as cur:
            row = await one(
                cur,
                """
                SELECT state,revision,wait_id,
                    CASE WHEN EXISTS (SELECT FROM runtime.rt_model_wait m
                        WHERE m.run_id=r.run_id AND m.consumed IS NULL) THEN 'model'
                        WHEN state='waiting' AND wait_id IS NULL THEN 'external' ELSE reason END AS reason,
                    COALESCE(choices,'{}') AS choices,outcome,result_id,goal_version,
                    (SELECT parent FROM runtime.rt_follow WHERE child=r.run_id AND kind='revision') AS replaces,
                    (SELECT child FROM runtime.rt_follow WHERE parent=r.run_id AND kind='revision') AS replaced_by
                FROM runtime.rt_run r JOIN runtime.rt_task USING(task_id)
                LEFT JOIN (SELECT * FROM runtime.rt_wait WHERE consumed IS NULL) active USING(run_id)
                WHERE run_id=%s AND owner=%s
                """,
                (run_id, owner(scope)),
            )
            if not row:
                raise Rejected(404, "NOT_FOUND")
            return Snapshot(**row)

    async def events(self, scope: Scope, run_id: UUID, after: int = 0):
        async with self._request() as cur:
            current = await one(
                cur,
                """
                SELECT revision FROM runtime.rt_run JOIN runtime.rt_task USING(task_id)
                WHERE run_id=%s AND owner=%s
                """,
                (run_id, owner(scope)),
            )
            if not current:
                raise Rejected(404, "NOT_FOUND")
            if after < 0 or after > current["revision"]:
                raise Rejected(409, "INVALID_CURSOR")
            await cur.execute(
                """
                SELECT seq,event FROM runtime.rt_event WHERE run_id=%s AND seq>%s ORDER BY seq
                """,
                (run_id, after),
            )
            return await cur.fetchall()

    async def decide(self, scope: Scope, run_id: UUID, command: Decision, *, intake=None):
        async with self._request("DECISION_UNCONFIRMED") as cur:
            run = await one(
                cur,
                """
                SELECT r.*,handler,producer,request FROM runtime.rt_run r JOIN runtime.rt_task USING(task_id)
                WHERE run_id=%s AND owner=%s FOR UPDATE OF r
                """,
                (run_id, owner(scope)),
            )
            if not run:
                raise Rejected(404, "NOT_FOUND")
            body = command.model_dump(mode="json")
            key = (owner(scope), command.command_id)
            # 같은 명령 ID가 다른 Run에 동시에 쓰인 경우도 하나로 직렬화한다.
            await cur.execute(
                "SELECT pg_advisory_xact_lock(132015,hashtext(%s))", (str(command.command_id),)
            )
            old = await one(
                cur,
                """
                SELECT c.run_id,c.decision,c.seq,c.checkpoint_id,
                       w.choices,t.request,t.producer
                FROM runtime.rt_client_command c
                JOIN runtime.rt_run r ON r.run_id=c.run_id
                JOIN runtime.rt_task t ON t.task_id=r.task_id AND t.owner=c.owner
                LEFT JOIN runtime.rt_wait w ON w.run_id=c.run_id
                    AND w.wait_id=(c.decision->>'wait_id')::uuid
                WHERE c.owner=%s AND c.command_id=%s
                """,
                key,
            )
            if old:
                receipts.require_current(self, scope, old)
            elif command.action != "cancel":
                receipts.require_current(self, scope, run)
            admission = receipts.Admission(scope, "command", command.command_id, intake)
            await admission.check(cur, old, command, run_id)

            def receipt(seq):
                return Receipt(
                    run_id=run_id, task_id=run["task_id"], handler=run["handler"], seq=seq
                )

            if old:
                if old["run_id"] != run_id or old["decision"] != body:
                    raise Rejected(409, "KEY_CONFLICT")
                return receipt(old["seq"])

            async def consume():
                if run["state"] == "ended":
                    if intake and command.wait_id:
                        raise Rejected(409, "STALE_WAIT")
                    raise Rejected(409, "ENDED")
                if command.action == "cancel":
                    seq = await stop_run(cur, run_id, "cancelled")
                else:
                    seq = await self._consume(cur, scope, run, command)
                await cur.execute(
                    """INSERT INTO runtime.rt_client_command
                       (owner,command_id,run_id,decision,seq,checkpoint_id)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        *key,
                        run_id,
                        Jsonb(body),
                        seq,
                        run["checkpoint_id"] if command.action == "answer" else None,
                    ),
                )
                return receipt(seq)

            result = await admission.apply(cur, consume)
        if isinstance(result, Rejected):
            raise result
        return result

    async def _consume(self, cur, scope, run, command):
        run_id = run["run_id"]
        wait = await one(
            cur,
            """
            SELECT * FROM runtime.rt_wait WHERE run_id=%s AND wait_id=%s AND consumed IS NULL
            AND expires_at>clock_timestamp() FOR UPDATE
            """,
            (run_id, command.wait_id),
        )
        reason = "question" if command.action == "answer" else "approval"
        if run["state"] != "waiting" or not wait or wait["reason"] != reason:
            raise Rejected(409, "STALE_WAIT")
        if command.action == "reject":
            spec = self.registry.lookup(run["handler"])
            if not spec.change or len(wait["choices"]) != 1:
                raise Rejected(403, "CHANGE_DENIED")
            spec.require(scope, Producer(run["producer"]), "approval", wait["choices"][0])
            return await stop_run(cur, run_id, "rejected")
        if command.action == "edit":
            spec = self.registry.lookup(run["handler"])
            if (
                not spec.authorize_edit
                or len(wait["choices"]) != 1
                or command.value_id in wait["choices"]
                or not spec.authorize_edit(
                    scope, command.wait_id, wait["choices"][0], command.value_id
                )
            ):
                raise Rejected(403, "EDIT_DENIED")
            spec.require(scope, Producer(run["producer"]), "approval", wait["choices"][0])
            spec.require(scope, Producer(run["producer"]), "approval", command.value_id)
            require_proposal(spec, scope, run["task_id"], wait["choices"][0], wait)
            operation = uuid4()
            digest, targets = proposal(spec, scope, run["task_id"], command.value_id, operation)
            # 편집은 새 대기만 발급한다. 원안의 남은 시간 안에 별도 승인이 필요하다.
            await cur.execute(
                """WITH previous AS (
                    UPDATE runtime.rt_wait SET consumed='edit'
                    WHERE wait_id=%s AND consumed IS NULL AND expires_at>clock_timestamp()
                    RETURNING run_id,reason,tool,expires_at
                ) INSERT INTO runtime.rt_wait(wait_id,run_id,reason,choices,tool,expires_at,
                                              operation_id,action_digest,approved_targets)
                SELECT %s,run_id,reason,%s,tool,expires_at,%s,%s,%s FROM previous""",
                (command.wait_id, uuid4(), [command.value_id], operation, digest, targets),
            )
            if not cur.rowcount:
                raise Rejected(409, "STALE_WAIT")
            return await emit(cur, run_id, "edit", source=command.wait_id)
        if reason == "question" and not wait["choices"]:
            self.registry.lookup(run["handler"]).require_answer(
                scope, command.wait_id, run["checkpoint_id"], command.value_id
            )
        elif command.value_id not in wait["choices"]:
            raise Rejected(422, "INVALID_CHOICE")
        elif reason == "question":
            self.registry.lookup(run["handler"]).require(
                scope, Producer(run["producer"]), "question", command.value_id
            )
        approve = command.action == "approve"
        operation = wait["operation_id"] if approve else None
        if approve:
            spec = self.registry.lookup(run["handler"])
            spec.require(scope, Producer(run["producer"]), "approval", command.value_id)
            if not spec.change:
                raise Rejected(403, "CHANGE_DENIED")
            await cur.execute(
                """SELECT e.proof,e.target,e.state FROM runtime.rt_follow f
                JOIN runtime.rt_effect e ON e.run_id=f.parent AND e.operation_id=f.reference
                WHERE f.child=%s AND f.kind='retry'""",
                (run_id,),
            )
            facts = await cur.fetchall()
            if facts:
                if not spec.targets or spec.targets(scope, command.value_id) != {
                    r["target"] for r in facts if r["state"] == "not_sent"
                }:
                    raise Rejected(403, "RETRY_TARGETS")
                for fact in facts:
                    spec.require(scope, Producer(run["producer"]), "proof", fact["proof"])
            require_proposal(spec, scope, run["task_id"], command.value_id, wait)
        job = await advance(
            cur,
            run_id,
            "change" if approve else "think",
            "user",
            tool=wait["tool"],
            checkpoint_id=run["checkpoint_id"],
            value_id=command.value_id,
            operation_id=operation,
            start_before=wait["expires_at"] if approve else None,
        )
        await cur.execute(
            """
            UPDATE runtime.rt_wait SET consumed=%s,next_job=%s,
                approved_at=CASE WHEN %s THEN clock_timestamp() END
            WHERE wait_id=%s AND expires_at>clock_timestamp()
            """,
            (command.action, job, approve, command.wait_id),
        )
        if not cur.rowcount:
            raise Rejected(409, "STALE_WAIT")
        return await emit(cur, run_id, command.action)

    async def status(self, scope: Scope, command_id: UUID):
        """내부 생산자 조회. 앱은 Intake.command_status로 원 제출 근거까지 묶어 확인한다."""
        return await receipts.lookup(self, scope, "command", command_id)

    async def request_status(self, scope: Scope, request_id: UUID):
        return await receipts.lookup(self, scope, "request", request_id)

    async def prune(self, before):
        """재전송 구간이 닫힌 시각을 운영자가 확정한 후 호출한다. 미해결 점유는 보존한다."""
        if before.utcoffset() is None:
            raise ValueError("timezone required")
        async with self.transaction() as cur:
            await cur.execute("SELECT name FROM runtime.rt_policy ORDER BY name FOR UPDATE")
            await cur.execute(
                """
                DELETE FROM runtime.rt_task WHERE task_id IN (
                    SELECT r.task_id FROM runtime.rt_run r
                    WHERE r.ended_at<LEAST(%s,clock_timestamp())
                    AND NOT EXISTS (SELECT FROM runtime.rt_dependency WHERE parent=r.task_id)
                    AND NOT EXISTS (SELECT FROM runtime.rt_follow WHERE parent=r.run_id)
                    AND NOT EXISTS (
                        SELECT FROM runtime.rt_feature f JOIN runtime.rt_feature_reply p USING(command_id)
                        WHERE f.run_id=r.run_id AND p.started_at IS NOT NULL
                        AND f.stopped_by IS NULL AND p.result IS NULL
                    )
                    AND NOT EXISTS (
                        SELECT FROM runtime.rt_ticket t LEFT JOIN runtime.rt_resource s USING(claim_id)
                        WHERE t.run_id=r.run_id AND (NOT t.released OR
                              (s.call_id IS NOT NULL AND (s.closed_at IS NULL OR s.closed_at>=%s)))
                    )
                    ORDER BY r.ended_at LIMIT 100 FOR UPDATE OF r SKIP LOCKED
                )
                """,
                (before, before),
            )
            count = cur.rowcount
            await views.prune(cur)
            await cur.execute("""
                WITH expired AS (
                    DELETE FROM runtime.rt_receipt WHERE expires_at<=clock_timestamp()
                    RETURNING owner,kind,key_id
                )
                DELETE FROM runtime.rt_client_command c USING expired e
                WHERE e.kind='command' AND c.owner=e.owner AND c.command_id=e.key_id
                """)
            await cur.execute(
                """
                DELETE FROM runtime.rt_resource WHERE claim_id IS NULL AND closed_at<LEAST(%s,clock_timestamp())
                """,
                (before,),
            )
            await cur.execute("""
                DELETE FROM runtime.rt_turn p WHERE NOT EXISTS (
                    SELECT FROM runtime.rt_task t WHERE t.user_id=p.user_id
                )
                """)
            await cur.execute(
                """
                DELETE FROM runtime.rt_instance i WHERE status='stopped'
                AND seen_at<%s AND NOT EXISTS (SELECT FROM runtime.rt_ticket t WHERE t.instance_id=i.instance_id)
                """,
                (before,),
            )
            return count
