"""웹에서 선택한 실행과 서버가 지정한 Android 일반 채팅을 7a 대기열에 맡긴다.

큐의 작업 단위는 최초 실행 또는 승인·답변을 받은 뒤 다음 대기까지의 한 턴이다.
입력·질문·승인·체크포인트와 도구 실행권은 모두 원래 Run이 관리한다.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass, field
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from psycopg.errors import LockNotAvailable
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.contracts import Scope
from app.core.config import RUNTIME_RETENTION_MINUTES
from app.runtime.resume_turn import ResumeWrite, WaitConflict, recover_turn, resume_ref

from .browser_session import Binding, BrowserService
from .queue.commands import (
    Access,
    Decision,
    Done,
    Failed,
    Handler,
    Producer,
    Registry,
    Rejected,
    Request,
    Work,
)
from .queue.jobs import JobQueue
from .queue.pool import WorkerPool
from .queue.receipts import Intake
from .queue.resources import finish_mock_lines
from .queue.store import capacity
from .read_intake import READ_KEY_PATTERN, ReadAdmission, ReadIntake, is_read_key
from .worker_turn import TurnLease

logger = logging.getLogger(__name__)
_NAME = "playground.turn"
_VERSION = 1
_KEY = f"{_NAME}@{_VERSION}"
_FULL = {"USER_LIMIT", "QUEUE_FULL"}


def first_turn_key(request_id: UUID) -> UUID:
    if is_read_key(request_id):
        return request_id
    return uuid5(NAMESPACE_URL, f"hearts.playground.turn.v1/{request_id}")


async def queued_origins(
    pool: AsyncConnectionPool, candidates: list[dict]
) -> list[tuple[str, str]]:
    """기동 시 직접 실행으로 보이는 행 중 원래 7a였던 실행을 한 번에 확인한다."""
    if not candidates:
        return []
    async with pool.connection() as conn:
        # 7a를 사용한 적이 없는 DB에는 큐 테이블을 만들지 않는다.
        table = await conn.execute("SELECT to_regclass('runtime.rt_task') AS name")
        if (await table.fetchone())["name"] is None:
            return []
        # 최초 턴 정산 전이면 공개 ID가 없다. 종료된 다른 실행의 키 재사용은 구분한다.
        rows = await conn.execute(
            """SELECT c.run_id, t.source_key FROM jsonb_to_recordset(%s)
                   AS c(run_id text, owner jsonb, first_key text, created_at timestamptz)
               JOIN runtime.rt_task t ON t.owner=c.owner
               JOIN runtime.rt_run r USING(task_id)
               WHERE t.producer='direct' AND t.handler=%s
                 AND (r.result_id::text=c.run_id OR
                      (t.source_key=c.first_key AND
                       (r.state<>'ended' OR t.created_at>=c.created_at)))""",
            (Jsonb(candidates), _KEY),
        )
        return [(row["run_id"], row["source_key"]) for row in await rows.fetchall()]


class QueueUnavailable(RuntimeError):
    """미확정 접수나 실행을 기존 경로로 보내지 않는다."""


class QueueFull(QueueUnavailable):
    """접수 전에 확정된 포화. 대기 중인 질문이나 승인은 소비하지 않는다."""


@dataclass
class _Turn:
    scope: Scope
    run_id: UUID
    key: UUID
    perform: Callable[[TurnLease], Awaitable[None]] | None
    admitted: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    queue_id: UUID | None = None
    restored: dict | None = field(default=None, repr=False)
    task: asyncio.Task | None = None
    error: BaseException | None = None
    closed: bool = False
    browsers: dict[UUID, Binding] = field(default_factory=dict)


class _Jobs(JobQueue):
    _next_prune = 0.0
    owns_lock: Callable[[], Awaitable[bool]] | None = None

    async def check(self, ticket, *, reference=None):
        if self.owns_lock and not await self.owns_lock():
            raise Rejected(409, "STALE_TICKET")
        await super().check(ticket, reference=reference)

    async def retire_unstarted(self, instance_id: UUID):
        # ready 전에 종료가 확인된 자체 풀만 평소 정리 대상에 넣는다.
        async with self.transaction() as cur:
            await cur.execute(
                """UPDATE runtime.rt_instance i SET status='stopped', seen_at=clock_timestamp()
                   WHERE instance_id=%s AND handlers=ARRAY[%s]::text[]
                     AND status IN ('starting','active') AND exit_proof IS NULL
                     AND NOT EXISTS (SELECT FROM runtime.rt_ticket h
                                     WHERE h.instance_id=i.instance_id)""",
                (instance_id, _KEY),
            )

    async def sweep(self):
        # 이 풀은 원 프로세스에서 발급한 턴만 담당한다. 다른 처리기의 외부 작업,
        # 대기, 회수나 재실행 판정을 대신하지 않는다.
        async with self.transaction() as cur:
            await finish_mock_lines(cur)
        now = asyncio.get_running_loop().time()
        if now >= self._next_prune:
            self._next_prune = now + 60
            try:
                await self.prune_turns()
            except LockNotAvailable:
                # 하위 기록의 연쇄 삭제까지 잠기면 정리 거래만 롤백하고 다음 주기에 대조한다.
                logger.warning("7a 만료 기록 잠금으로 정리 보류")
        return await self.recover(handler=_KEY)

    async def prune_turns(self):
        # 종료된 자체 턴과 그 영수증만 정리한다. 실행권 반납이 불명인 행은 남긴다.
        async with self.transaction() as cur:
            # 배정 주기(1초)와 SQL 제한(5초) 전에 잠금 경합만 식별한다.
            await cur.execute("SET LOCAL lock_timeout = '100ms'")
            await cur.execute(
                """WITH expired AS (
                       SELECT r.call_id FROM runtime.rt_resource r
                       WHERE r.claim_id IS NULL
                         AND r.closed_at<clock_timestamp()-make_interval(mins => %s)
                         AND (EXISTS (SELECT FROM runtime.rt_mock_line m WHERE m.call_id=r.call_id
                                      FOR UPDATE SKIP LOCKED)
                              OR EXISTS (SELECT FROM runtime.rt_kat_line k WHERE k.call_id=r.call_id
                                         FOR UPDATE SKIP LOCKED))
                       FOR UPDATE OF r SKIP LOCKED
                   )
                   DELETE FROM runtime.rt_resource r USING expired WHERE r.call_id=expired.call_id""",
                (RUNTIME_RETENTION_MINUTES,),
            )
            await cur.execute(
                """DELETE FROM runtime.rt_receipt
                   WHERE kind='request' AND state='issued' AND expires_at<=clock_timestamp()
                     AND key_id::text LIKE %s""",
                (READ_KEY_PATTERN,),
            )
            await cur.execute(
                """
                WITH expired AS (
                    SELECT t.task_id, r.run_id FROM runtime.rt_task t
                    JOIN runtime.rt_run r USING(task_id)
                    WHERE t.handler=%s AND r.state='ended'
                      AND r.ended_at<clock_timestamp() - make_interval(mins => %s)
                      AND NOT EXISTS (
                          SELECT FROM runtime.rt_feature f JOIN runtime.rt_feature_reply p USING(command_id)
                          WHERE f.run_id=r.run_id AND p.started_at IS NOT NULL
                            AND f.stopped_by IS NULL AND p.result IS NULL
                      )
                      AND NOT EXISTS (
                          SELECT FROM runtime.rt_ticket h LEFT JOIN runtime.rt_resource s USING(claim_id)
                          WHERE h.run_id=r.run_id AND (NOT h.released OR
                              (s.call_id IS NOT NULL AND s.closed_at IS NULL)))
                    ORDER BY r.ended_at LIMIT 100 FOR UPDATE OF r SKIP LOCKED
                ), receipts AS (
                    DELETE FROM runtime.rt_receipt WHERE run_id IN (SELECT run_id FROM expired)
                )
                DELETE FROM runtime.rt_task WHERE task_id IN (SELECT task_id FROM expired)
                """,
                (_KEY, RUNTIME_RETENTION_MINUTES),
            )
            await cur.execute(
                """
                DELETE FROM runtime.rt_turn p WHERE p.lane='user'
                    AND p.last_dispatch<clock_timestamp() - make_interval(mins => %s)
                    AND NOT EXISTS (SELECT FROM runtime.rt_task t WHERE t.user_id=p.user_id)
                """,
                (RUNTIME_RETENTION_MINUTES,),
            )
            await cur.execute(
                """
                DELETE FROM runtime.rt_instance i
                WHERE status='stopped' AND handlers=ARRAY[%s]::text[]
                  AND NOT EXISTS (SELECT FROM runtime.rt_ticket t WHERE t.instance_id=i.instance_id)
                """,
                (_KEY,),
            )


async def erase_turns(conn, scope: Scope) -> bool:
    """계정 삭제 거래에서 해당 범위의 7a 턴만 정리한다. 처리 중이면 거래를 보류한다."""
    if not await (
        await conn.execute("SELECT 1 WHERE to_regclass('runtime.rt_task') IS NOT NULL")
    ).fetchone():
        return True
    pair = (_KEY, str(scope.user_id), str(scope.assistant_id))
    pending = await conn.execute(
        """
        SELECT 1 FROM runtime.rt_task t JOIN runtime.rt_run r USING(task_id)
        WHERE handler=%s AND user_id=%s AND owner->>'assistant_id'=%s
          AND (r.state <> 'ended' OR EXISTS (
              SELECT FROM runtime.rt_ticket h WHERE h.run_id=r.run_id AND NOT h.released))
        LIMIT 1
        """,
        pair,
    )
    if await pending.fetchone():
        return False
    if await (
        await conn.execute("SELECT 1 WHERE to_regclass('runtime.rt_kat_line') IS NOT NULL")
    ).fetchone():
        # 진행 중이거나 종료를 확인할 수 없는 실제 회선은 턴 삭제로도 반납하지 않는다.
        active = await conn.execute(
            """SELECT 1 FROM runtime.rt_resource r JOIN runtime.rt_kat_line k USING(call_id)
               WHERE r.owner->>'user_id'=%s AND r.owner->>'assistant_id'=%s
                 AND r.closed_at IS NULL LIMIT 1""",
            pair[1:],
        )
        if await active.fetchone():
            return False
        await conn.execute(
            """DELETE FROM runtime.rt_resource r USING runtime.rt_kat_line k
               WHERE r.call_id=k.call_id AND r.closed_at IS NOT NULL
                 AND r.owner->>'user_id'=%s AND r.owner->>'assistant_id'=%s""",
            pair[1:],
        )
    if await (
        await conn.execute("SELECT 1 WHERE to_regclass('runtime.rt_mock_line') IS NOT NULL")
    ).fetchone():
        await conn.execute(
            """DELETE FROM runtime.rt_resource r USING runtime.rt_mock_line m
               WHERE r.call_id=m.call_id AND r.owner->>'user_id'=%s AND r.owner->>'assistant_id'=%s""",
            pair[1:],
        )
    await conn.execute(
        """DELETE FROM runtime.rt_receipt WHERE kind='request' AND state='issued'
           AND key_id::text LIKE %s
           AND owner->>'user_id'=%s AND owner->>'assistant_id'=%s""",
        (READ_KEY_PATTERN, *pair[1:]),
    )
    await conn.execute(
        """
        WITH owned AS (
            SELECT t.task_id, r.run_id FROM runtime.rt_task t JOIN runtime.rt_run r USING(task_id)
            WHERE handler=%s AND user_id=%s AND owner->>'assistant_id'=%s
        ), receipts AS (
            DELETE FROM runtime.rt_receipt WHERE run_id IN (SELECT run_id FROM owned)
        )
        DELETE FROM runtime.rt_task WHERE task_id IN (SELECT task_id FROM owned)
        """,
        pair,
    )
    await conn.execute(
        """
        DELETE FROM runtime.rt_turn p WHERE user_id=%s AND lane='user'
          AND NOT EXISTS (SELECT FROM runtime.rt_task t WHERE t.user_id=p.user_id)
        """,
        (str(scope.user_id),),
    )
    return True


class TurnQueue:
    """Runtime DB의 단일 API 소유자 안에서만 유효한 참조와 Worker 수명."""

    def __init__(self, url: str):
        # LISTEN 연결을 기존 체크포인트·복원 풀에서 빌리지 않는다.
        self._pool = AsyncConnectionPool(
            url,
            min_size=1,
            max_size=3,
            timeout=5,
            open=False,
            check=AsyncConnectionPool.check_connection,
            kwargs={
                "autocommit": True,
                "connect_timeout": 3,
                "prepare_threshold": None,
                "options": "-c search_path=runtime -c statement_timeout=5000",
            },
        )
        self._turns: dict[UUID, _Turn] = {}
        self.browser = BrowserService.for_turns(self._turns)
        handler = Handler(
            _NAME,
            _VERSION,
            frozenset({Producer.DIRECT}),
            self._execute,
            self._authorize,
            browser=self.browser,
        )
        self._jobs = _Jobs(self._pool, Registry(handler))
        from .mock_phone import MockPhones

        self.mock_phones = MockPhones(self._jobs)
        self.reads = ReadIntake(self._jobs)
        self._workers = WorkerPool(self._jobs)
        self._lock = asyncio.Lock()
        self._driver: asyncio.Task | None = None
        self._closed = False

    @property
    def available(self):
        return not self._closed and (self._driver is None or not self._driver.done())

    async def start(self):
        async with self._lock:
            if (
                not self._closed
                and self._driver is not None
                and self._driver.done()
                and not self._workers.ready.is_set()
            ):
                # ready 이전에 종료된 풀은 배정을 시작한 적이 없다. 실패한 TaskGroup이
                # 끝난 뒤 같은 접수·선점 보류 목록을 유지하며 실행부만 다시 만든다.
                await asyncio.gather(self._driver, return_exceptions=True)
                if self._workers.instance_id is not None:
                    try:
                        await self._jobs.retire_unstarted(self._workers.instance_id)
                    except Exception as exc:
                        logger.warning("7a 기동 실패 정리 미확정 (%s)", type(exc).__name__)
                        raise QueueUnavailable from None
                self._workers = WorkerPool(self._jobs)
                self._driver = None
            if not self.available:
                raise QueueUnavailable
            if self._driver is None:
                try:
                    # 첫 연결은 setup에서 풀의 5초 제한으로 얻는다. open(wait=True)의
                    # 시간 초과로 풀 자체가 영구 폐쇄되는 일을 피한다.
                    await self._pool.open()
                    await self._jobs.setup()
                    self._driver = asyncio.create_task(self._workers.run(), context=Context())
                except Exception as exc:
                    logger.warning("7a 대기열 준비 실패 (%s)", type(exc).__name__)
                    raise QueueUnavailable from None
            ready = asyncio.create_task(self._workers.ready.wait())
            try:
                await asyncio.wait(
                    (ready, self._driver), timeout=8, return_when=asyncio.FIRST_COMPLETED
                )
                if not self.available or not self._workers.ready.is_set():
                    raise QueueUnavailable
            finally:
                ready.cancel()

    async def prepare(self, scope: Scope):
        await self.start()
        try:
            async with self._jobs.transaction() as cur:
                await capacity(cur, scope, background=False)
        except Rejected as exc:
            if exc.code in _FULL:
                raise QueueFull from None
            raise QueueUnavailable from None
        except Exception as exc:
            logger.warning("7a 대기열 확인 실패 (%s)", type(exc).__name__)
            raise QueueUnavailable from None

    async def close(self):
        self._closed = True
        if self._driver is not None:
            self._workers.stop()
            try:
                async with asyncio.timeout(35):
                    await self._driver
            except Exception as exc:
                logger.warning("7a 실행부 종료 미확정 (%s)", type(exc).__name__)
        await self._pool.close()

    def _authorize(self, scope, producer, name, role, ref):
        if producer != Producer.DIRECT or name != _NAME or role not in ("input", "result"):
            return False
        if role == "result":
            return any(
                turn.run_id == ref and turn.scope == scope and turn.finished.is_set()
                for turn in self._turns.values()
            )
        turn = self._turns.get(ref)
        if turn is not None:
            return turn.scope == scope and not turn.closed
        # 완료한 첫 턴은 조회만 가능하다. _execute는 살아 있는 턴을 별도로 요구한다.
        return any(
            entry.evidence == ref
            and entry.current(scope, entry.owner_key)
            and entry.admitted.done()
            and entry.run_id is not None
            for entry in self.reads.entries.values()
        )

    async def _execute(self, work: Work, access: Access):
        turn = self._turns.get(work.input_id)
        if turn is None or turn.scope != work.scope or turn.task is not None:
            return Failed()
        # LISTEN이 접수 응답보다 앞서도 원 거래를 확인하기 전에는 호출하지 않는다.
        await turn.admitted.wait()
        if turn.closed or turn.perform is None or work.ticket.run_id != turn.queue_id:
            return Failed()
        await access.check()
        if turn.closed or turn.task is not None:
            return Failed()
        turn.task = asyncio.current_task()
        try:
            await turn.perform(
                TurnLease(
                    work,
                    access,
                    turn.run_id,
                    turn.key,
                    lambda: not turn.closed and not turn.finished.is_set(),
                )
            )
            return Done(result_id=turn.run_id)
        except (asyncio.CancelledError, Exception) as exc:
            turn.error = exc
            return Failed()
        finally:
            turn.finished.set()

    async def _submit(self, scope: Scope, ref: UUID, key: UUID, read: ReadAdmission | None):
        # 사전 검사와 저장 사이에 포화된 경우에만 동일한 턴으로 기다린다.
        # 저장 응답 유실 등 접수 여부가 불명인 경우는 다시 제출하지 않는다.
        request = Request(name=_NAME, input_id=ref)
        deadline = asyncio.get_running_loop().time() + 120
        while self.available:
            try:
                if read is not None:
                    intake = Intake(self._jobs, read.authorize)
                    try:
                        return await intake.submit(scope, key, request)
                    except Rejected as exc:
                        if exc.code != "SUBMIT_UNCONFIRMED":
                            raise
                        # 응답만 유실됐다면 원 거래를 한 번 조회한다. 재제출하지 않는다.
                        status = await intake.request_status(scope, key)
                        if status.state != "accepted" or status.run_id is None:
                            raise
                        return status
                return await self._jobs.direct(scope, request, key)
            except Rejected as exc:
                if exc.code not in _FULL or asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(0.5)
        raise QueueUnavailable

    async def dispatch(
        self, scope: Scope, run_id: UUID, key: UUID, perform: Callable[[TurnLease], Awaitable[None]]
    ):
        await self.start()
        # 같은 키가 재접수돼도 다른 프로세스/턴의 업무를 새 작업으로 실행하지 않는다.
        read = self.reads.entries.get(key)
        if is_read_key(key) and (
            read is None
            or read.scope != scope
            or read.run_id != run_id
            or read.admitted.done()
            or read.evidence in self._turns
        ):
            raise QueueUnavailable
        ref = read.evidence if read else uuid4()
        turn = self._turns[ref] = _Turn(scope, run_id, key, perform)
        try:
            try:
                receipt = await self._submit(scope, ref, key, read)
                turn.queue_id = receipt.run_id
                if read:
                    read.finish(turn.queue_id)
                turn.admitted.set()
            except Exception as exc:
                logger.warning("7a 처리 미확정 (%s)", type(exc).__name__)
                raise QueueUnavailable from None
            await self._settle(turn)
        finally:
            await self._retire(ref, turn)

    async def _retire(self, ref: UUID, turn: _Turn, *, suspend: bool = False):
        if suspend and turn.queue_id and not turn.finished.is_set():
            self._jobs.unconfirmed.add(turn.queue_id)
        turn.closed = True
        turn.admitted.set()
        self._turns.pop(ref, None)
        if not turn.finished.is_set():
            if turn.task and not turn.task.cancelling():
                turn.task.cancel()
            if turn.queue_id and not suspend:
                try:
                    await self._jobs.decide(
                        turn.scope, turn.queue_id, Decision(command_id=uuid4(), action="cancel")
                    )
                except Exception as exc:
                    logger.warning("7a 중단 기록 미확정 (%s)", type(exc).__name__)
            if turn.task:
                await asyncio.gather(turn.task, return_exceptions=True)

    def bind_resume(self, scope: Scope, run_id: UUID, key: UUID, queue_id: UUID, value: dict):
        # 첫 Worker가 다른 복원 대상까지 선점할 수 있으므로 기동 전에 모두 연결한다.
        ref = resume_ref(run_id, key)
        if ref in self._turns:
            raise WaitConflict
        self._turns[ref] = _Turn(scope, run_id, key, None, queue_id=queue_id, restored=value)
        self._jobs.unconfirmed.add(queue_id)

    async def discard_bound(self, scope: Scope, run_id: UUID, ref: UUID):
        # 복원 직후 실행 자리를 얻기 전에 취소하면 resume의 finally에 진입하지 않는다.
        turn = self._turns.get(ref)
        if turn and turn.run_id == run_id and turn.scope == scope and turn.perform is None:
            try:
                await self.start()
            except QueueUnavailable:
                pass
            try:
                await self._retire(ref, turn)
            finally:
                self._jobs.unconfirmed.discard(turn.queue_id)

    async def _register_resume(self, turn, key, ref, write, uncertain):
        async def save(cur, queue_id):
            # 커밋 직후 연결이 끊겨도 취소할 원 작업을 식별한다. 실행은 확정 후에만 연다.
            turn.queue_id = queue_id
            self._jobs.unconfirmed.add(queue_id)
            await write.save(cur)

        request = Request(name=_NAME, input_id=ref)
        deadline = asyncio.get_running_loop().time() + 120
        while self.available:
            try:
                receipt = await self._jobs.direct(turn.scope, request, key, save=save)
                return receipt.run_id
            except Exception as exc:
                if isinstance(exc, Rejected) and exc.code in _FULL and turn.queue_id is None:
                    if asyncio.get_running_loop().time() >= deadline:
                        return None
                    await asyncio.sleep(0.5)
                    continue
                # 예외만으로 롤백을 가정하지 않는다. 확정 전에는 같은 키도 다시 보내지 않는다.
                while True:
                    try:
                        return await write.confirm(self._jobs)
                    except Rejected as error:
                        if error.status != 503:
                            raise WaitConflict from None
                    except Exception as error:
                        logger.warning("7a 후속 접수 조회 미확정 (%s)", type(error).__name__)
                    uncertain()
                    await asyncio.sleep(1)
        return None

    async def resume(
        self,
        scope: Scope,
        run_id: UUID,
        key: UUID,
        perform: Callable[[TurnLease], Awaitable[None]],
        write: ResumeWrite | None,
        *,
        accepted: Callable[[], None],
        uncertain: Callable[[], None],
        suspending: Callable[[], bool],
    ) -> bool:
        """False는 이전 대기가 그대로 남은 경우다. 복원은 원 작업만 기다린다."""
        ref = resume_ref(run_id, key)
        turn = self._turns.get(ref)
        if write is None:
            if not turn or turn.run_id != run_id or turn.scope != scope or turn.perform is not None:
                raise WaitConflict
            turn.perform = perform
        else:
            if (
                turn
                or write.scope != scope
                or write.value.get("run_id") != str(run_id)
                or write.value.get("worker_turn") != str(key)
                or write.value.get("resume_input") != str(ref)
            ):
                raise WaitConflict
            turn = self._turns[ref] = _Turn(scope, run_id, key, perform)
        try:
            while True:
                try:
                    await self.start()
                    break
                except QueueUnavailable:
                    if write is not None:
                        return False
                    if self._closed or (self._workers.ready.is_set() and not self.available):
                        raise
                    # 복원한 작업은 이미 접수됐다. 새 실행 없이 기존 Worker 준비만 기다린다.
                    uncertain()
                    await asyncio.sleep(1)
            if write is not None:
                queue_id = await self._register_resume(turn, key, ref, write, uncertain)
                if queue_id is None:
                    self._jobs.unconfirmed.discard(turn.queue_id)
                    turn.queue_id = None
                    return False
                if turn.queue_id != queue_id:
                    raise WaitConflict
            elif turn.restored is not None:
                # 미진입 티켓이 남았으면 기존 sweep이 같은 작업을 회수할 때까지 기다린다.
                # unconfirmed를 풀기 직전에 영수증·원본·미진입 여부를 다시 확인한다.
                while True:
                    try:
                        match = await recover_turn(self._pool, scope, turn.restored)
                    except Exception as exc:
                        logger.warning("7a 기동 후속 대조 미확정 (%s)", type(exc).__name__)
                    else:
                        if not match or match[0] != turn.queue_id:
                            raise WaitConflict
                        if match[1]:
                            turn.restored = None
                            break
                    if not self.available:
                        raise WaitConflict
                    await asyncio.sleep(1)
            accepted()
            turn.admitted.set()
            self._jobs.unconfirmed.discard(turn.queue_id)
            await self._settle(turn)
            return True
        finally:
            try:
                await self._retire(ref, turn, suspend=suspending())
            finally:
                if not suspending():
                    self._jobs.unconfirmed.discard(turn.queue_id)

    async def _settle(self, turn: _Turn):
        try:
            await self._wait(turn)
        except asyncio.CancelledError:
            # 대기 카드 공개 직후 서버가 종료돼도 Worker의 정산이 끝날 때까지
            # 해당 턴의 입력·결과 참조를 유효하게 유지한다.
            if turn.finished.is_set():
                try:
                    await self._wait(turn)
                except Exception as exc:
                    logger.warning("7a 종료 정산 미확정 (%s)", type(exc).__name__)
            raise
        except Exception as exc:
            logger.warning("7a 처리 미확정 (%s)", type(exc).__name__)
            if isinstance(turn.error, WaitConflict) or (turn.task and not turn.finished.is_set()):
                # 실행 중 Dispatcher가 중단되면 이전 Worker가 아직 쓰는 중일 수 있다.
                # 호출자가 실행권 없이 실패 표식을 덮어쓰지 않는다.
                raise WaitConflict from None
            raise QueueUnavailable from None
        if turn.error is not None:
            raise turn.error

    async def _snapshot(self, turn: _Turn):
        try:
            return await self._jobs.snapshot(turn.scope, turn.queue_id)
        except (Rejected, TimeoutError) as exc:
            if isinstance(exc, Rejected) and exc.status != 503:
                raise
            # 배정·정산 한도 안에서 일시적 조회 실패만 재확인한다. 실행 참조는 유지한다.
            return None

    async def _wait(self, turn: _Turn):
        # 배정 대기와 정산 확인에는 기한을 둔다. 이미 시작한 업무에는 기존 실행의
        # 시간 제한을 적용한다. 실행 중에는 추가 DB 조회 없이 완료 신호를 기다린다.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 120
        # 새 접수가 닫혀도 이미 끝난 실행의 정산은 Worker 종료까지 허용한다.
        while not self._driver.done():
            try:
                async with asyncio.timeout(1):
                    await turn.finished.wait()
            except TimeoutError:
                if turn.task is not None:
                    continue
                if loop.time() >= deadline:
                    break
            if turn.finished.is_set():
                async with asyncio.timeout(10):
                    while not self._driver.done():
                        snapshot = await self._snapshot(turn)
                        if snapshot and snapshot.state == "ended":
                            if turn.error is not None or snapshot.result_id == turn.run_id:
                                return
                            raise QueueUnavailable
                        await asyncio.sleep(0.05)
                break
            snapshot = await self._snapshot(turn)
            if snapshot and snapshot.state == "ended":
                break
        raise QueueUnavailable
