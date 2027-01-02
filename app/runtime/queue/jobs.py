"""여러 실행부의 선점 순서와 한도를 쓰기 DB에서 직렬화한다."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import UUID, uuid4

from psycopg import Rollback
from psycopg.types.json import Jsonb

from app.contracts.interfaces import ActionConflict
from app.contracts.task import Scope
from app.memory.idempotency import PersistentOperationStore, action_digest

from . import external, features, model_wait, views
from .commands import (
    Done,
    External,
    Failed,
    Next,
    Producer,
    Recorded,
    Rejected,
    Ticket,
    Unconfirmed,
    Wait,
    Work,
)
from .store import Commands, advance, emit, notify, one, owner, proposal, require_proposal, stop_run

PICK = Path(__file__).with_name("pick.sql").read_text()


def ticket_of(row):
    return Ticket(**{key: row[key] for key in Ticket.model_fields})


async def policy(cur):
    return await one(cur, "SELECT * FROM runtime.rt_policy WHERE name='claim' FOR UPDATE")


async def locked(cur, ticket, *, recovery=False):
    if not recovery and not await one(
        cur,
        """SELECT 1 FROM runtime.rt_instance WHERE instance_id=%s
        AND status IN ('active','draining') AND exit_proof IS NULL FOR SHARE""",
        (ticket.instance_id,),
    ):
        return None, None
    run = await one(
        cur,
        """
        SELECT r.*,t.owner,t.producer,t.handler,t.request,t.source_key,
        approved.action_digest,approved.approved_targets,
        r.start_before > clock_timestamp() AS model_use_valid,
        (SELECT to_jsonb(m) || jsonb_build_object('source_ticket', to_jsonb(h))
         FROM runtime.rt_model_wait m LEFT JOIN runtime.rt_ticket h ON h.claim_id=m.claim_id
         WHERE m.next_job=r.job_id) AS model_resume,
        ARRAY(SELECT e.proof FROM runtime.rt_follow f JOIN runtime.rt_effect e
              ON e.run_id=f.parent AND e.operation_id=f.reference
              WHERE f.child=r.run_id AND f.kind='retry') AS retry_proofs,
        ARRAY(SELECT e.target FROM runtime.rt_follow f JOIN runtime.rt_effect e
              ON e.run_id=f.parent AND e.operation_id=f.reference
              WHERE f.child=r.run_id AND f.kind='retry' AND e.state='not_sent'
              ORDER BY e.target) AS retry_targets,
        (SELECT w.wait_id FROM runtime.rt_wait w WHERE w.run_id=r.run_id AND w.next_job=r.job_id
         AND w.consumed='answer' AND cardinality(w.choices)=0) AS text_wait
        FROM runtime.rt_run r JOIN runtime.rt_task t USING(task_id)
        LEFT JOIN runtime.rt_wait approved ON approved.operation_id=r.operation_id
             AND approved.run_id=r.run_id AND approved.consumed='approve'
             AND approved.choices=ARRAY[r.value_id] AND (r.kind='verify' OR approved.next_job=r.job_id)
        WHERE r.run_id=%s FOR UPDATE OF r
        """,
        (ticket.run_id,),
    )
    if not run:
        return None, None
    row = await one(
        cur,
        """
        SELECT *,lease_until>clock_timestamp() AS valid,
            EXISTS(SELECT FROM runtime.rt_feature f WHERE f.claim_id=h.claim_id AND f.consumed)
                AS used_feature
        FROM runtime.rt_ticket h
        WHERE claim_id=%s AND run_id=%s FOR UPDATE
        """,
        (ticket.claim_id, ticket.run_id),
    )
    if not row or ticket_of(row) != ticket or row["released"]:
        return None, None
    if row["used_feature"] or run["resume_call_id"]:
        await features.load_results(cur, run, ticket)
    return run, row


def current(run, row):
    return (
        run
        and run["state"] == "busy"
        and not row["settled"]
        and row["valid"]
        and all(run[key] == row[key] for key in ("job_id", "generation", "kind"))
    )


async def release_slot(cur, ticket):
    await cur.execute(
        "UPDATE runtime.rt_ticket SET released=true WHERE claim_id=%s", (ticket.claim_id,)
    )
    await cur.execute(
        """
        UPDATE runtime.rt_resource SET closed_at=clock_timestamp()
        WHERE claim_id=%s AND NOT started AND closed_at IS NULL
        """,
        (ticket.claim_id,),
    )
    await notify(cur)


class JobQueue(Commands):
    candidates: Callable[[], Awaitable[list[UUID] | None]] | None = None

    def __init__(self, pool, registry):
        super().__init__(pool, registry)
        # 단일 API 프로세스가 자기 접수 거래의 결과를 대조 중인 경우에만 선점을 늦춘다.
        self.unconfirmed: set[UUID] = set()

    async def register(self):
        instance = uuid4()
        async with self.transaction() as cur:
            await cur.execute(
                """
                INSERT INTO runtime.rt_instance(instance_id,status,handlers) VALUES (%s,'starting',%s)
                """,
                (instance, self.registry.keys()),
            )
        return instance

    async def transition(self, instance, status):
        previous = {"active": "starting", "draining": "active", "stopped": "draining"}[status]
        async with self.transaction() as cur:
            await policy(cur)
            row = await one(
                cur,
                """
                UPDATE runtime.rt_instance SET status=%s,seen_at=clock_timestamp()
                WHERE instance_id=%s AND status=%s AND (%s <> 'stopped' OR NOT EXISTS (
                    SELECT FROM runtime.rt_ticket WHERE instance_id=%s AND NOT released
                )) RETURNING instance_id
                """,
                (status, instance, previous, status, instance),
            )
            if not row:
                raise Rejected(409, "INSTANCE_STATE")

    async def claim(
        self,
        instance: UUID,
        worker: int,
        claim_id: UUID,
        *,
        reconcile=False,
        eligible: list[UUID] | None = None,
        stopping: Callable[[], bool] | None = None,
    ) -> Ticket | None:
        async with self.transaction() as cur:
            state = await policy(cur)
            node = await one(
                cur,
                """
                SELECT * FROM runtime.rt_instance WHERE instance_id=%s FOR UPDATE
                """,
                (instance,),
            )
            old = await one(cur, "SELECT * FROM runtime.rt_ticket WHERE claim_id=%s", (claim_id,))
            if old:
                if old["instance_id"] != instance or old["worker_id"] != worker:
                    raise Rejected(409, "CLAIM_CONFLICT")
                return None if old["released"] or node["exit_proof"] else ticket_of(old)
            if not node or node["status"] != "active":
                return None
            if await one(
                cur,
                """
                SELECT 1 FROM runtime.rt_ticket WHERE instance_id=%s AND worker_id=%s AND NOT released
                """,
                (instance, worker),
            ):
                raise Rejected(409, "WORKER_OCCUPIED")
            # 잠금을 기다리는 중 종료돼도 이미 커밋된 티켓은 위에서 대조한다.
            if reconcile or (stopping is not None and stopping()):
                return None
            supported = list(set(node["handlers"]).intersection(self.registry.keys()))
            blocked = list(self.unconfirmed)
            # 다른 실행부도 접수 대조가 끝난 턴만 선점한다. 잠금과 한도는 원래 거래에서 검사한다.
            user = await one(cur, PICK, ("user", supported, blocked, eligible))
            background = await one(cur, PICK, ("background", supported, blocked, eligible))
            if not user and not background:
                return None
            turn = state["turn"]
            if user and background:
                pick = background if turn == 3 else user
                turn = (turn + 1) % 4
            else:
                pick = user or background
            run_id = pick["run_id"]
            # 쿼리 인자를 만든 뒤 새 접수가 커밋됐을 수 있다.
            if run_id in self.unconfirmed:
                return None
            row = await one(
                cur,
                """
                UPDATE runtime.rt_run SET state='busy',generation=generation+1
                WHERE run_id=%s AND job_id=%s AND state='ready' AND ready_at<=clock_timestamp()
                AND (start_before IS NULL OR start_before>clock_timestamp())
                RETURNING generation
                """,
                (run_id, pick["job_id"]),
            )
            if not row:
                return None
            ticket = Ticket(
                claim_id=claim_id,
                run_id=run_id,
                job_id=pick["job_id"],
                generation=row["generation"],
                kind=pick["kind"],
                instance_id=instance,
                worker_id=worker,
            )
            await cur.execute(
                """
                INSERT INTO runtime.rt_ticket(
                    claim_id,run_id,job_id,generation,kind,instance_id,worker_id,
                    user_id,lane,dispatch,lease_until)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '30 seconds')
                """,
                (
                    claim_id,
                    run_id,
                    ticket.job_id,
                    ticket.generation,
                    ticket.kind,
                    instance,
                    worker,
                    pick["user_id"],
                    pick["lane"],
                    state["dispatch"] + 1,
                ),
            )
            if pick["tool"]:
                await cur.execute(
                    """
                    INSERT INTO runtime.rt_resource(call_id,claim_id,owner,tool) VALUES (%s,%s,%s,%s)
                    """,
                    (uuid4(), claim_id, Jsonb(pick["owner"]), pick["tool"]),
                )
            await cur.execute(
                """
                INSERT INTO runtime.rt_turn VALUES (%s,%s,clock_timestamp())
                ON CONFLICT(lane,user_id) DO UPDATE SET last_dispatch=excluded.last_dispatch
                """,
                (pick["lane"], pick["user_id"]),
            )
            await cur.execute(
                """
                UPDATE runtime.rt_policy SET dispatch=dispatch+1,turn=%s WHERE name='claim'
                """,
                (turn,),
            )
            await emit(cur, run_id, "assigned")
            # 쓰기 도중 종료되면 티켓, 도구 예약, 배정 차례와 이벤트를 함께 되돌린다.
            if stopping is not None and stopping():
                raise Rollback()
            return ticket
        return None

    async def sweep(self):
        await self.recover()
        async with self.transaction() as cur:
            await external.sweep(cur)
        async with self.transaction() as cur:
            await model_wait.sweep(cur, self.registry)
        async with self.transaction() as cur:
            await cur.execute("""
                SELECT r.run_id,CASE WHEN r.kind='verify' THEN 'unconfirmed'
                    WHEN r.state='waiting' OR r.start_before<=statement_timestamp()
                    THEN 'expired' ELSE 'blocked' END AS reason
                FROM runtime.rt_run r
                WHERE (r.state='ready' AND (r.start_before<=statement_timestamp() OR EXISTS (
                    SELECT FROM runtime.rt_dependency d JOIN runtime.rt_run p ON p.task_id=d.parent
                    WHERE d.task_id=r.task_id AND p.state='ended' AND p.outcome <> 'succeeded'
                ))) OR (r.state='waiting' AND EXISTS (
                    SELECT FROM runtime.rt_wait w WHERE w.run_id=r.run_id AND w.consumed IS NULL
                    AND w.expires_at<=statement_timestamp()
                ))
                ORDER BY r.run_id LIMIT 100 FOR UPDATE OF r SKIP LOCKED
                """)
            rows = await cur.fetchall()
            for row in rows:
                await stop_run(cur, row["run_id"], row["reason"])
            return len(rows)

    async def interrupted(self, tickets: tuple[Ticket, ...]) -> set[UUID]:
        """알림은 힌트일 뿐이다. 한 문장으로 이 기동의 실제 실행권을 대조한다."""
        if not tickets:
            return set()
        async with self.transaction() as cur:
            await cur.execute(
                """
                SELECT h.* FROM runtime.rt_ticket h
                JOIN runtime.rt_run r USING(run_id)
                JOIN runtime.rt_instance i USING(instance_id)
                WHERE h.claim_id=ANY(%s) AND NOT h.released AND NOT h.settled
                  AND h.entry_id IS NOT NULL AND h.lease_until>clock_timestamp()
                  AND i.exit_proof IS NULL AND i.status IN ('active','draining')
                  AND r.state='busy' AND r.job_id=h.job_id AND r.generation=h.generation
                  AND r.kind=h.kind
                """,
                ([t.claim_id for t in tickets],),
            )
            live = {ticket_of(row) for row in await cur.fetchall()}
            return {t.claim_id for t in tickets if t not in live}

    async def confirm_exit(self, instance_id: UUID, proof_id: UUID):
        """기동 종료를 직접 확인한 감독자 전용. 통신 단절은 증거가 아니다."""
        if not isinstance(proof_id, UUID):
            raise Rejected(422, "INVALID_PROOF")
        async with self._request("EXIT_UNCONFIRMED") as cur:
            await policy(cur)
            node = await one(
                cur,
                "SELECT * FROM runtime.rt_instance WHERE instance_id=%s FOR UPDATE",
                (instance_id,),
            )
            if not node:
                raise Rejected(404, "NOT_FOUND")
            if node["exit_proof"] == proof_id:
                return False
            if node["exit_proof"] or await one(
                cur, "SELECT 1 FROM runtime.rt_instance WHERE exit_proof=%s", (proof_id,)
            ):
                raise Rejected(409, "EXIT_CONFLICT")
            await cur.execute(
                """UPDATE runtime.rt_instance SET status='stopped',exit_proof=%s,
                seen_at=clock_timestamp() WHERE instance_id=%s""",
                (proof_id, instance_id),
            )
            await notify(cur)
            return True

    async def recover(self, *, handler: str | None = None):
        """동시에 최대 8개의 미반납 티켓만 있다. 후보는 잠금 뒤 다시 대조한다."""
        async with self.transaction() as cur:
            await cur.execute("""
                SELECT h.* FROM runtime.rt_ticket h JOIN runtime.rt_instance i USING(instance_id)
                WHERE NOT released AND i.exit_proof IS NOT NULL
                AND lease_until<=statement_timestamp() ORDER BY dispatch LIMIT 8
                """)
            candidates = [ticket_of(row) for row in await cur.fetchall()]
        recovered = 0
        for ticket in candidates:
            async with self.transaction() as cur:
                await policy(cur)
                node = await one(
                    cur,
                    """SELECT exit_proof FROM runtime.rt_instance
                    WHERE instance_id=%s AND status='stopped' FOR UPDATE""",
                    (ticket.instance_id,),
                )
                if not node or not node["exit_proof"]:
                    continue
                run, row = await locked(cur, ticket, recovery=True)
                if not row or row["valid"] or (handler is not None and run["handler"] != handler):
                    continue
                if not row["settled"] and run["state"] != "ended":
                    if run["state"] != "busy" or any(
                        run[k] != row[k] for k in ("job_id", "generation", "kind")
                    ):
                        continue
                    await self._interrupted_job(cur, run, row, ticket)
                await release_slot(cur, ticket)
                recovered += 1
        return recovered

    async def _interrupted_job(self, cur, run, row, ticket):
        if ticket.kind == "change":
            approval = await one(
                cur,
                """SELECT started_by,approved_at,action_digest FROM runtime.rt_wait
                WHERE run_id=%s AND next_job=%s AND operation_id=%s AND consumed='approve'
                FOR UPDATE""",
                (ticket.run_id, ticket.job_id, run["operation_id"]),
            )
            if not approval or not approval["approved_at"] or not approval["action_digest"]:
                await stop_run(cur, ticket.run_id, "unconfirmed")
                return
            try:
                claimed = await PersistentOperationStore.has_claim_in_tx(
                    cur.connection, run["operation_id"], approval["action_digest"]
                )
            except ActionConflict:
                await stop_run(cur, ticket.run_id, "unconfirmed")
                return
            if not claimed and not approval["started_by"]:
                await stop_run(cur, ticket.run_id, "not_started")
            else:
                await self._verify(cur, run)
        elif not row["entry_id"]:
            await cur.execute(
                "UPDATE runtime.rt_run SET state='ready' WHERE run_id=%s", (ticket.run_id,)
            )
            await emit(cur, ticket.run_id, "recovered")
        else:
            # 진입 뒤 저장되지 않은 판단·조회는 서버 재시작만으로 반복하지 않는다.
            await stop_run(
                cur, ticket.run_id, "unconfirmed" if ticket.kind == "verify" else "interrupted"
            )

    async def _verify(self, cur, run, follow=None):
        deadline = await one(
            cur,
            """SELECT LEAST(approved_at+interval '2 hours',%s::timestamptz) AS until
            FROM runtime.rt_wait WHERE run_id=%s AND operation_id=%s AND approved_at IS NOT NULL
            AND approved_at+interval '2 hours'>clock_timestamp()""",
            (follow.start_before if follow else None, run["run_id"], run["operation_id"]),
        )
        if not deadline:
            await stop_run(cur, run["run_id"], "unconfirmed")
            return
        await advance(
            cur,
            run["run_id"],
            "verify",
            "user" if run["producer"] == "direct" else "background",
            checkpoint_id=follow.checkpoint_id if follow else run["checkpoint_id"],
            value_id=run["value_id"],
            operation_id=run["operation_id"],
            start_before=deadline["until"],
        )
        await emit(cur, run["run_id"], "verification_pending")

    def _load(self, run, ticket):
        spec = self.registry.lookup(run["handler"])
        scope = Scope.model_validate(run["owner"])
        producer = Producer(run["producer"])
        work = Work(
            ticket=ticket,
            scope=scope,
            task_id=run["task_id"],
            input_id=run["request"]["input_id"],
            voice=run["request"]["voice"],
            checkpoint_id=run["checkpoint_id"],
            value_id=run["value_id"],
            operation_id=run["operation_id"],
            tool=run["tool"],
            origin=run["origin"] or run["run_id"],
            retry_targets=tuple(run["retry_targets"]),
            model_result_id=model_wait.restore(run, ticket, spec),
        )
        spec.require(scope, producer, "input", work.input_id)
        features.recheck(spec, work, run)
        for proof in run["retry_proofs"]:
            spec.require(scope, producer, "proof", proof)
        if producer == Producer.SCHEDULE:
            spec.require(scope, producer, "schedule", UUID(run["source_key"].split("/")[0]))
        if work.checkpoint_id:
            spec.require(scope, producer, "checkpoint", work.checkpoint_id)
        if run["text_wait"]:
            spec.require_answer(scope, run["text_wait"], work.checkpoint_id, work.value_id)
        elif work.value_id:
            spec.require(
                scope, producer, "approval" if work.operation_id else "question", work.value_id
            )
        if work.tool and work.tool not in spec.tools:
            raise Rejected(403, "TOOL_DENIED")
        if ticket.kind == "change" and not (spec.change and work.operation_id and work.value_id):
            raise Rejected(403, "CHANGE_DENIED")
        if ticket.kind in ("change", "verify"):
            require_proposal(spec, scope, work.task_id, work.value_id, run)
        if (
            ticket.kind == "change"
            and work.retry_targets
            and (not spec.targets or spec.targets(scope, work.value_id) != set(work.retry_targets))
        ):
            raise Rejected(403, "RETRY_TARGETS")
        return spec, work, producer

    async def enter(self, ticket: Ticket, entry_id: UUID, *, reconcile=False):
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not current(run, row):
                return None
            if row["entry_id"] and (not reconcile or row["entry_id"] != entry_id):
                return None
            try:
                spec, work, _ = self._load(run, ticket)
            except Rejected as exc:
                if exc.status == 503 and not row["entry_id"]:
                    await self._return(cur, ticket)
                elif exc.status in (403, 422) or exc.code == "ACTION_CHANGED":
                    await stop_run(
                        cur,
                        ticket.run_id,
                        "unconfirmed" if ticket.kind == "verify" else "forbidden",
                    )
                else:
                    raise
                return None
            allowed = await one(
                cur,
                """
                UPDATE runtime.rt_ticket h SET entry_id=%s FROM runtime.rt_run r
                WHERE r.run_id=h.run_id AND claim_id=%s AND lease_until>clock_timestamp()
                AND (start_before IS NULL OR start_before>clock_timestamp())
                AND NOT EXISTS (
                    SELECT FROM runtime.rt_dependency d JOIN runtime.rt_run p ON p.task_id=d.parent
                    WHERE d.task_id=r.task_id AND p.outcome IS DISTINCT FROM 'succeeded'
                ) RETURNING h.claim_id
                """,
                (entry_id, ticket.claim_id),
            )
            if not allowed:
                await stop_run(
                    cur, ticket.run_id, "unconfirmed" if ticket.kind == "verify" else "expired"
                )
                return None
        return spec, work

    async def _return(self, cur, ticket):
        await cur.execute(
            "UPDATE runtime.rt_run SET state='ready' WHERE run_id=%s", (ticket.run_id,)
        )
        await emit(cur, ticket.run_id, "returned")
        await release_slot(cur, ticket)

    async def revoke(self, ticket):
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not current(run, row) or row["entry_id"]:
                return False
            await self._return(cur, ticket)
            return True

    async def renew(self, ticket):
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not current(run, row) or not row["entry_id"]:
                return False
            await cur.execute(
                """
                UPDATE runtime.rt_ticket SET lease_until=clock_timestamp()+interval '30 seconds'
                WHERE claim_id=%s AND lease_until>clock_timestamp()
                """,
                (ticket.claim_id,),
            )
            return cur.rowcount == 1

    async def settle(self, ticket, outcome):
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not current(run, row) or not row["entry_id"]:
                return False
            started = ticket.kind == "change" and await one(
                cur,
                """SELECT 1 FROM runtime.rt_wait
                    WHERE started_by=%s AND operation_id=%s AND next_job=%s AND run_id=%s""",
                (ticket.claim_id, run["operation_id"], ticket.job_id, ticket.run_id),
            )
            try:
                spec, work, producer = self._load(run, ticket)
                recorded = outcome if isinstance(outcome, Recorded) else None
                if recorded:
                    outcome = recorded.result
                spec.validate(work, producer, outcome)
                if isinstance(outcome, model_wait.ModelPause) and any(
                    item["claim_id"] == ticket.claim_id
                    and item["model_call_id"] == outcome.model_call_id
                    for item in run.get("feature_results", ())
                ):
                    # 직접 응답이 먼저 확정됐다. 늦은 인계로 그 Worker의 완료를 막지 않는다.
                    return False
                operation, digest, targets = None, None, None
                if isinstance(outcome, Wait) and outcome.reason == "approval":
                    operation = uuid4()
                    digest, targets = proposal(
                        spec, work.scope, work.task_id, outcome.choices[0], operation
                    )
                if (
                    ticket.kind == "change"
                    and not started
                    and isinstance(outcome, (Done, Next, External))
                ):
                    raise Rejected(409, "NOT_STARTED")
                if recorded:
                    try:
                        async with cur.connection.transaction():
                            await views.record_history(cur, run, recorded.events)
                    except ValueError:
                        raise Rejected(409, "HISTORY_CONFLICT") from None
            except Rejected as exc:
                if exc.status == 503:
                    raise
                if started or ticket.kind == "verify":
                    # 결과 검증 거부는 외부 변경 실패의 근거가 아니다.
                    await stop_run(cur, ticket.run_id, "unconfirmed")
                    outcome = None
                else:
                    outcome = Failed()
            if isinstance(outcome, model_wait.ModelPause):
                await model_wait.bind(cur, run, ticket, outcome, spec)
            elif isinstance(outcome, External):
                try:
                    await external.bind(cur, run, ticket, outcome)
                except Rejected as exc:
                    if exc.code != "EXTERNAL_MISMATCH":
                        raise
                    await stop_run(cur, ticket.run_id, "unconfirmed")
            elif isinstance(outcome, Unconfirmed):
                if ticket.kind == "change":
                    await self._interrupted_job(cur, run, row, ticket)
                else:
                    await stop_run(cur, ticket.run_id, "unconfirmed")
            elif isinstance(outcome, Failed):
                await stop_run(cur, ticket.run_id, "failed")
            elif isinstance(outcome, Done):
                result_id = outcome.result_id
                if producer == Producer.READ:
                    result_id = await self._collect(cur, work, spec.name, outcome)
                status = "succeeded" if result_id else "conflict"
                if outcome.effects:
                    states = {e.state for e in outcome.effects}
                    if states != {"applied"}:
                        status = (
                            "partial_failed"
                            if "applied" in states
                            else ("unconfirmed" if "unknown" in states else "failed")
                        )
                    try:
                        # 증거 충돌은 이 묶음만 되돌리고 다른 워커는 계속 실행한다.
                        async with cur.connection.transaction():
                            await cur.executemany(
                                """INSERT INTO runtime.rt_effect
                                (operation_id,run_id,target,proof,state) VALUES (%s,%s,%s,%s,%s)
                                ON CONFLICT DO NOTHING""",
                                [
                                    (work.operation_id, ticket.run_id, e.target, e.proof, e.state)
                                    for e in sorted(outcome.effects, key=lambda e: e.proof)
                                ],
                            )
                            if cur.rowcount != len(outcome.effects):
                                raise Rejected(409, "EVIDENCE_CONFLICT")
                    except Rejected:
                        status, result_id = "unconfirmed", None
                await stop_run(cur, ticket.run_id, status, result_id)
            elif isinstance(outcome, Wait):
                await cur.execute(
                    """
                    UPDATE runtime.rt_run SET state='waiting',job_id=NULL,kind=NULL,lane=NULL,resume_call_id=NULL,
                        ready_at=NULL,start_before=NULL,tool=NULL,checkpoint_id=%s WHERE run_id=%s
                    """,
                    (outcome.checkpoint_id, ticket.run_id),
                )
                await cur.execute(
                    """
                    INSERT INTO runtime.rt_wait(wait_id,run_id,reason,choices,tool,expires_at,
                                                operation_id,action_digest,approved_targets)
                    VALUES (%s,%s,%s,%s,%s,LEAST(%s,clock_timestamp()+interval '30 minutes'),%s,%s,%s)
                    """,
                    (
                        uuid4(),
                        ticket.run_id,
                        outcome.reason,
                        list(outcome.choices),
                        outcome.tool,
                        outcome.expires_at,
                        operation,
                        digest,
                        targets,
                    ),
                )
                await emit(cur, ticket.run_id, outcome.reason)
            elif isinstance(outcome, Next) and ticket.kind == "change":
                await self._verify(cur, run, outcome)
            elif isinstance(outcome, Next):
                await advance(
                    cur,
                    ticket.run_id,
                    "think",
                    "user" if producer == Producer.DIRECT else "background",
                    tool=outcome.tool,
                    checkpoint_id=outcome.checkpoint_id,
                    start_before=outcome.start_before,
                )
                await emit(cur, ticket.run_id, "continued")
            await cur.execute(
                """
                UPDATE runtime.rt_ticket SET settled=true WHERE claim_id=%s AND lease_until>clock_timestamp()
                """,
                (ticket.claim_id,),
            )
            if not cur.rowcount:
                raise Rejected(409, "LEASE_LOST")
        return True

    async def _collect(self, cur, work, name, result):
        identity = (owner(work.scope), name, result.event_id)
        row = await one(
            cur,
            """
            INSERT INTO runtime.rt_read VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING result_id
            """,
            (*identity, work.ticket.run_id, work.input_id, result.cursor_id, result.result_id),
        )
        if not row:
            row = await one(
                cur,
                """
                SELECT result_id FROM runtime.rt_read WHERE owner=%s AND name=%s AND event_id=%s AND input_id=%s
                """,
                (*identity, work.input_id),
            )
        return row["result_id"] if row else None

    async def release(self, ticket):
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not row or (not row["settled"] and run["state"] != "ended"):
                return False
            await release_slot(cur, ticket)
            return True

    async def check(self, ticket, *, reference=None):
        """모델·도구 경계에서 유효한 실행권과 현재 참조 권한을 다시 확인한다."""
        async with self.transaction() as cur:
            run, row = await locked(cur, ticket)
            if not current(run, row) or not row["entry_id"]:
                raise Rejected(409, "STALE_TICKET")
            spec, work, producer = self._load(run, ticket)
            # 최초 진입 기한은 enter에서 검사한다. 변경 권한은 전송 직전까지 유효해야 한다.
            if (
                ticket.kind in ("change", "verify")
                and run["start_before"]
                and not await one(
                    cur, "SELECT 1 WHERE clock_timestamp()<%s", (run["start_before"],)
                )
            ):
                raise Rejected(409, "EXPIRED")
            if ticket.kind in ("change", "verify"):
                approval = await one(
                    cur,
                    """SELECT action_digest FROM runtime.rt_wait
                    WHERE run_id=%s AND operation_id=%s AND consumed='approve'
                    AND (%s OR ((tool IS DISTINCT FROM 'phone' OR approved_at+interval '5 minutes'>clock_timestamp())
                        AND (started_by IS NULL OR allowed_until>clock_timestamp())))
                    """,
                    (ticket.run_id, work.operation_id, ticket.kind == "verify"),
                )
                if (
                    not approval
                    or not spec.action
                    or action_digest(
                        spec.action(work.scope, work.task_id, work.operation_id, work.value_id)
                    )
                    != approval["action_digest"]
                ):
                    raise Rejected(409, "ACTION_CHANGED")
            if reference is not None:
                role, ref = reference
                spec.require(work.scope, producer, role, ref)

    async def released(self, ticket):
        async with self.transaction() as cur:
            row = await one(
                cur,
                "SELECT * FROM runtime.rt_ticket WHERE claim_id=%s FOR UPDATE",
                (ticket.claim_id,),
            )
            return bool(row and row["released"] and ticket_of(row) == ticket)
