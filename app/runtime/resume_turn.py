"""7a의 대기 입력과 후속 턴을 한 거래로 저장하고 같은 접수만 대조한다."""

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, UUID, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.contracts import Approval, ApprovalStatus, Clarification, Scope, TaskStatus
from app.core.config import RUNTIME_RETENTION_MINUTES

from .queue.commands import Registry, Rejected, Request
from .queue.jobs import JobQueue
from .queue.store import one, owner

if TYPE_CHECKING:
    from .runs import RunRecord


class WaitConflict(Exception):
    """원 대기를 확인할 수 없어 이전 메모리 상태를 다시 쓰면 안 된다."""


def resume_ref(run_id: UUID, key: UUID) -> UUID:
    """승인·답변 본문 없이 원 실행과 후속 접수 키에만 묶이는 입력 참조."""
    return uuid5(NAMESPACE_URL, f"hearts.playground.resume.v1/{run_id}/{key}")


def _resume(scope: Scope, value: dict) -> "RunRecord":
    from .runs import RunRecord

    try:
        record = RunRecord.model_validate(value)
        if (
            record.waiting
            or record.check
            or record.view_version is not None
            or record.voice_character
            or not record.request_id
            or not record.worker_turn
            or record.task.scope != scope
            or record.task.source != "user"
            or record.resume_input != resume_ref(record.run_id, record.worker_turn)
        ):
            raise Rejected(409, "STALE_WAIT")
        approval = record.approval
        if approval and (
            approval.action.task_id != record.task.task_id
            or approval.action.scope != scope
            or approval.status == ApprovalStatus.PENDING
        ):
            raise Rejected(409, "STALE_WAIT")
        if question := record.clarification:
            if question.status != "answered" or not record.answer:
                raise Rejected(409, "STALE_WAIT")
            question.model_copy(update={"status": "pending"}).resolve(record.answer)
        elif (
            record.answer
            or not approval
            or approval.status
            not in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED)
        ):
            raise Rejected(409, "STALE_WAIT")
        return record
    except ValueError:
        raise Rejected(409, "STALE_WAIT") from None


async def _locked(cur, record: "RunRecord"):
    # 먼저 잠금을 얻어 이전 거래의 결과를 확인한다. 조회로 보관 기한을 연장하지 않는다.
    row = await one(
        cur,
        """WITH locked AS MATERIALIZED (
               SELECT value, updated_at, expires_at FROM runtime.store
               WHERE prefix='runs' AND key=%s AND value->'task'->'scope'=%s FOR UPDATE)
           SELECT value, updated_at FROM locked WHERE expires_at>clock_timestamp()""",
        (str(record.run_id), owner(record.task.scope)),
    )
    if not row:
        raise Rejected(409, "STALE_WAIT")
    return row


@dataclass(frozen=True, repr=False)
class ResumeWrite:
    scope: Scope
    previous: UUID
    pending: Approval | Clarification
    value: dict
    volatile: bool = False

    def _require_wait(self, row, record: "RunRecord") -> None:
        from .runs import RunRecord

        try:
            old = RunRecord.for_restore(str(record.run_id), row["value"], row["updated_at"])
        except ValueError:
            raise Rejected(409, "STALE_WAIT") from None
        if (
            not old
            or not old.waiting
            or old.check
            or old.voice_character
            or not old.worker_turn
            or old.worker_turn != self.previous
            or old.worker_turn == record.worker_turn
            or old.task != record.task
            or old.request_id != record.request_id
            or old.log_key_id != record.log_key_id
            or old.usage_key_id != record.usage_key_id
            or old.mode != record.mode
            or old.bedrock_preset != record.bedrock_preset
            or old.routes != record.routes
            or old.decision_7c != record.decision_7c
            or old.browser_route != record.browser_route
            or old.phone_route != record.phone_route
            or old.queued_previous != record.queued_previous
            or self.pending.status != "pending"
        ):
            raise Rejected(409, "STALE_WAIT")
        if isinstance(self.pending, Clarification):
            if (
                old.clarification != self.pending
                or old.approval != record.approval
                or record.clarification != self.pending.model_copy(update={"status": "answered"})
            ):
                raise Rejected(409, "STALE_WAIT")
        else:
            decision = record.approval
            if old.approval != self.pending or not decision or record.clarification:
                raise Rejected(409, "STALE_WAIT")
            # Run.decide가 허용한 수정 인자만 다를 수 있다. 승인 대상과 나머지 초안은 고정한다.
            action = self.pending.action
            if decision.status == ApprovalStatus.APPROVED and not self.pending.recovery_reason:
                action = action.model_copy(update={"arguments": decision.action.arguments})
            expected = self.pending.model_copy(update={"status": decision.status, "action": action})
            if decision != expected:
                raise Rejected(409, "STALE_WAIT")

    async def save(self, cur) -> None:
        """큐의 신규 접수 거래 안에서만 호출한다. 만료·삭제된 실행을 다시 만들지 않는다."""
        record = _resume(self.scope, self.value)
        if self.volatile:
            # 메모리 전용 7c 조회는 원문을 DB로 옮기지 않는다. 같은 턴 접수가 확정돼야
            # Run에서 답변을 소비하며, 프로세스를 넘는 복원 대상에는 포함하지 않는다.
            if not isinstance(self.pending, Clarification) or not await one(
                cur, "SELECT 1 WHERE clock_timestamp()<%s", (self.pending.expires_at,)
            ):
                raise Rejected(409, "STALE_WAIT")
            return
        self._require_wait(await _locked(cur, record), record)
        expired = (
            isinstance(self.pending, Approval) and record.approval.status == ApprovalStatus.EXPIRED
        )
        await cur.execute(
            """UPDATE runtime.store SET value=%s, updated_at=clock_timestamp(),
                      expires_at=clock_timestamp()+make_interval(mins => %s), ttl_minutes=%s
               WHERE prefix='runs' AND key=%s AND expires_at>clock_timestamp()
                 AND (clock_timestamp()>=%s)=%s""",
            (
                Jsonb(self.value),
                RUNTIME_RETENTION_MINUTES,
                RUNTIME_RETENTION_MINUTES,
                str(record.run_id),
                self.pending.expires_at,
                expired,
            ),
        )
        if cur.rowcount != 1:
            raise Rejected(409, "STALE_WAIT")

    async def confirm(self, jobs: JobQueue) -> UUID | None:
        """원래 대기와 등록 부재가 함께 확인된 경우에만 미접수로 판정한다."""
        record = _resume(self.scope, self.value)
        async with jobs.transaction() as cur:
            await cur.execute("SELECT name FROM runtime.rt_policy WHERE name='submit' FOR UPDATE")
            if not self.volatile:
                row = await _locked(cur, record)
                if row["value"] == self.value:
                    return await _registration(cur, record)
                self._require_wait(row, record)
            if await one(
                cur,
                """SELECT 1 FROM runtime.rt_task
                   WHERE owner=%s AND producer='direct' AND source_key=%s
                   UNION ALL SELECT 1 FROM runtime.rt_receipt
                   WHERE owner=%s AND kind='request' AND key_id=%s""",
                (owner(self.scope), str(record.worker_turn), owner(self.scope), record.worker_turn),
            ):
                if self.volatile:
                    return await _registration(cur, record)
                raise Rejected(409, "STALE_WAIT")
            return None


async def _registration(cur, record: "RunRecord") -> UUID:
    queue_id, ready = await _unentered(cur, record)
    if not ready:
        raise Rejected(409, "STALE_WAIT")
    return queue_id


async def _unentered(cur, record: "RunRecord") -> tuple[UUID, bool]:
    from .queued_turn import _KEY, _NAME

    if record.worker_claim or record.worker_operation or record.worker_outcome:
        raise Rejected(409, "STALE_WAIT")
    request = Request(name=_NAME, input_id=record.resume_input)
    row = await one(
        cur,
        """SELECT r.run_id, r.state, r.job_id, r.generation FROM runtime.rt_task t
           JOIN runtime.rt_run r USING(task_id)
           JOIN runtime.rt_receipt h ON h.run_id=r.run_id AND h.owner=t.owner
           JOIN runtime.rt_event e ON e.run_id=r.run_id AND e.seq=1 AND e.event='accepted'
           WHERE t.owner=%s AND t.producer='direct' AND t.source_key=%s
             AND t.handler=%s AND t.request=%s
             AND h.kind='request' AND h.key_id=%s AND h.state='accepted' AND h.evidence_id IS NULL
             AND h.issued_at<=clock_timestamp() AND h.expires_at>clock_timestamp()
             AND r.origin IS NULL AND r.goal_version=1 AND r.kind='think' AND r.lane='user'
             AND r.checkpoint_id IS NULL AND r.operation_id IS NULL AND r.tool IS NULL
             AND r.value_id IS NULL AND r.start_before IS NULL AND r.resume_call_id IS NULL
           FOR SHARE OF r""",
        (
            owner(record.task.scope),
            str(record.worker_turn),
            _KEY,
            Jsonb(request.model_dump(mode="json")),
            record.worker_turn,
        ),
    )
    if not row:
        raise Rejected(409, "STALE_WAIT")
    # 진입 전 선점만 남아 있으면 같은 작업을 먼저 묶고 회수가 끝나기 전까지 배정을 막는다.
    if await one(
        cur,
        "SELECT 1 FROM runtime.rt_ticket WHERE run_id=%s AND entry_id IS NOT NULL",
        (row["run_id"],),
    ):
        raise Rejected(409, "STALE_WAIT")
    ticket = await one(
        cur,
        """SELECT job_id, generation FROM runtime.rt_ticket
        WHERE run_id=%s AND NOT released""",
        (row["run_id"],),
    )
    if row["state"] == "ready" and not ticket:
        return row["run_id"], True
    if (
        row["state"] == "busy"
        and ticket
        and all(row[k] == ticket[k] for k in ("job_id", "generation"))
    ):
        return row["run_id"], False
    raise Rejected(409, "STALE_WAIT")


async def recover_turn(
    pool: AsyncConnectionPool, scope: Scope, value: dict
) -> tuple[UUID, bool] | None:
    """Worker를 열기 전에 이미 접수되고 한 번도 진입하지 않은 턴만 다시 연결한다."""
    try:
        record = _resume(scope, value)
        async with pool.connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                if (await _locked(cur, record))["value"] != value:
                    return None
                return await _unentered(cur, record)
    except Rejected:
        return None


async def recover_tickets(pool: AsyncConnectionPool) -> None:
    # 기동 시엔 TurnQueue의 별도 풀이 아직 열리지 않았다. 기존 회수 조건을 그대로 쓴다.
    from .queued_turn import _KEY

    await JobQueue(pool, Registry()).recover(handler=_KEY)


@dataclass(frozen=True, repr=False)
class InterruptedTurn:
    """최초 복구 시 읽은 원본이 그대로 남아 있을 때만 결과를 대조하고 닫는다."""

    record: "RunRecord"
    value: dict

    async def _state(self, cur):
        from .queued_turn import _KEY, _NAME

        record = self.record
        row = await one(
            cur,
            """
            SELECT r.state, r.outcome, r.result_id, t.request, t.handler,
                   w.claim_id, w.released, w.entry_id, w.kind, w.settled,
                   (i.status='stopped' AND i.exit_proof IS NOT NULL
                    AND w.lease_until<=clock_timestamp()) AS reclaimed,
                   EXISTS (SELECT FROM runtime.rt_receipt h
                       WHERE h.run_id=r.run_id AND h.owner=t.owner
                         AND h.kind='request' AND h.key_id=%s AND h.state='accepted'
                         AND h.evidence_id IS NULL AND h.issued_at<=clock_timestamp()
                         AND h.expires_at>clock_timestamp()) AS accepted
            FROM runtime.rt_task t JOIN runtime.rt_run r USING(task_id)
            LEFT JOIN runtime.rt_ticket w ON w.run_id=r.run_id AND w.generation=r.generation
            LEFT JOIN runtime.rt_instance i USING(instance_id)
            WHERE t.owner=%s AND t.producer='direct' AND t.source_key=%s
            FOR SHARE OF r""",
            (record.worker_turn, owner(record.task.scope), str(record.worker_turn)),
        )
        try:
            if (await _locked(cur, record))["value"] != self.value:
                raise WaitConflict
        except Rejected:
            raise WaitConflict from None
        if row and (row["state"] == "busy" or row["released"] is False):
            return "busy"
        if not record.worker_claim:
            return "interrupted"
        try:
            _resume(record.task.scope, self.value)
        except Rejected:
            return "unknown"
        if (
            row
            and row["handler"] == _KEY
            and row["request"]
            == Request(name=_NAME, input_id=record.resume_input).model_dump(mode="json")
            and row["state"] == "ended"
            and row["outcome"] in ("failed", "interrupted")
            and not row["result_id"]
            and row["accepted"]
            and row["claim_id"] == record.worker_claim
            and row["entry_id"]
            and row["kind"] == "think"
            and row["released"]
            and (row["settled"] or row["reclaimed"])
            and record.approval
            and record.approval.status == ApprovalStatus.APPROVED
            and record.worker_operation == record.approval.action.operation_id
        ):
            return "lookup"
        return "unknown"

    async def state(self, pool: AsyncConnectionPool):
        async with pool.connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                return await self._state(cur)

    async def close(self, pool: AsyncConnectionPool, marker: dict) -> None:
        async with pool.connection() as conn, conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                state = await self._state(cur)
                if state == "busy" and marker["terminal"] != TaskStatus.CANCELLED:
                    raise WaitConflict
                await cur.execute(
                    """UPDATE runtime.store SET value=%s WHERE prefix='runs' AND key=%s
                       AND expires_at>clock_timestamp()""",
                    (Jsonb(marker), str(self.record.run_id)),
                )
                if cur.rowcount != 1:
                    raise WaitConflict
