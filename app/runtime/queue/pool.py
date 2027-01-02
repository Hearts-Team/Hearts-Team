"""Runtime 소유자가 명시적으로 시작하는 Dispatcher와 고정 실행부."""

import asyncio
from contextvars import Context
from functools import partial
from uuid import uuid4

import psycopg

from app.contracts.interfaces import ActionConflict
from app.memory.idempotency import PersistentOperationStore

from .commands import Access, Failed, JobFailure, Rejected, Ticket, Unconfirmed
from .features import Service, submit
from .jobs import JobQueue
from .resources import start_change, start_tool


class WorkerPool:
    SIZE = 8
    _STOP_POLL_SECONDS = 1.0

    def __init__(self, queue: JobQueue, *, poll_seconds=1.0, drain_seconds=30.0):
        self.queue = queue
        if poll_seconds <= 0 or drain_seconds <= 0:
            raise ValueError("positive timeouts required")
        self.poll_seconds = poll_seconds
        self.drain_seconds = drain_seconds
        self.instance_id = None
        self.ready = asyncio.Event()
        self._wake = asyncio.Event()
        self._check_stops = asyncio.Event()
        self._active: dict[Ticket, asyncio.Task] = {}
        self._started = False
        self._stopping = False
        self._idle = asyncio.Queue(maxsize=self.SIZE)
        self._mail = [asyncio.Queue(maxsize=1) for _ in range(self.SIZE)]
        self._workers = []
        self._errors = []

    def stop(self):
        self._stopping = True
        self._wake.set()

    async def run(self):
        """한 번만 시작한다. stop은 배정을 닫고 커밋된 작업이 정리될 때까지 기다린다."""
        if self._started:
            raise RuntimeError("already started")
        self._started = True
        self.instance_id = await self.queue.register()
        async with asyncio.TaskGroup() as group:
            listening = asyncio.Event()
            listener = group.create_task(self._listen(listening))
            watcher = group.create_task(self._watch_stops())
            for index in range(self.SIZE):
                worker = group.create_task(self._worker(index), context=Context())
                self._workers.append(worker)
            await listening.wait()
            await self.queue.sweep()
            await self.queue.transition(self.instance_id, "active")
            self.ready.set()
            try:
                await self._dispatch()
            except Exception as exc:
                self._errors.append(exc)
            finally:
                self.stop()
                await self.queue.transition(self.instance_id, "draining")
            async with asyncio.timeout(self.drain_seconds):
                for worker, box in zip(self._workers, self._mail, strict=True):
                    if not worker.done():
                        await box.put(None)
                # 한 Worker의 취소를 다른 티켓의 갱신과 정리로 전파하지 않는다.
                await asyncio.gather(*self._workers, return_exceptions=True)
            watcher.cancel()
            listener.cancel()
        if self._errors:
            raise ExceptionGroup("Runtime dispatch stopped", self._errors)
        await self.queue.transition(self.instance_id, "stopped")

    async def _listen(self, listening):
        # 알림 전용 연결 하나. 나머지 DB 연결은 실행 중에 점유하지 않는다.
        while True:
            try:
                async with self.queue.pool.connection() as conn:
                    if not conn.autocommit:
                        raise RuntimeError("autocommit connection required for LISTEN")
                    try:
                        await conn.execute("LISTEN rt_queue")
                        await conn.execute("LISTEN rt_stop")
                        listening.set()
                        self._wake.set()
                        self._check_stops.set()
                        async for message in conn.notifies():
                            if message.channel == "rt_queue":
                                self._wake.set()
                            elif message.channel == "rt_stop" and any(
                                str(t.run_id) == message.payload for t in self._active
                            ):
                                self._check_stops.set()
                    finally:
                        if not conn.closed:
                            await conn.execute("UNLISTEN rt_queue")
                            await conn.execute("UNLISTEN rt_stop")
            except psycopg.OperationalError:
                if not listening.is_set():
                    raise
                await asyncio.sleep(self.poll_seconds)

    async def _watch_stops(self):
        # Dispatcher가 배정을 닫은 뒤에도 남은 자식의 취소와 정리를 기다린다.
        interval = min(self.poll_seconds, self._STOP_POLL_SECONDS)
        while True:
            try:
                async with asyncio.timeout(interval):
                    await self._check_stops.wait()
            except TimeoutError:
                pass
            self._check_stops.clear()
            tickets = tuple(self._active)
            if not tickets:
                continue
            try:
                stopped = await self.queue.interrupted(tickets)
            except psycopg.OperationalError:
                # 연결 장애는 취소 근거가 아니다. 재연결 알림 또는 다음 조회 때 대조한다.
                continue
            for ticket in tickets:
                if ticket.claim_id in stopped:
                    self._interrupt(ticket)

    def _interrupt(self, ticket):
        # 같은 Worker의 다음 Job이나 이미 취소 처리 중인 자식에 재차 신호를 보내지 않는다.
        job = self._active.pop(ticket, None)
        if job is not None:
            job.cancel()

    async def _dispatch(self):
        loop = asyncio.get_running_loop()
        next_sweep = loop.time() + self.poll_seconds
        while not self._stopping:
            self._wake.clear()
            if loop.time() >= next_sweep:
                await self.queue.sweep()
                next_sweep = loop.time() + self.poll_seconds
            if not self._idle.empty() and not self._stopping:
                options = {"stopping": lambda: self._stopping}
                if self.queue.candidates:
                    options["eligible"] = await self.queue.candidates()
                    # 다른 프로세스에 접수 목록을 묻는 중에 종료 신호를 받을 수 있다.
                    if self._stopping:
                        break
                index = self._idle.get_nowait()
                claim = uuid4()
                try:
                    ticket = await self.queue.claim(self.instance_id, index, claim, **options)
                except psycopg.OperationalError:
                    # 이전 연결을 반환한 뒤 정책 잠금으로 커밋 종료를 확인한다.
                    ticket = await self.queue.claim(self.instance_id, index, claim, reconcile=True)
                if ticket:
                    if self._workers[index].done():
                        await self.queue.revoke(ticket)
                        raise RuntimeError("worker stopped before delivery")
                    self._mail[index].put_nowait(ticket)
                    continue
                self._idle.put_nowait(index)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)
            except TimeoutError:
                pass

    async def _worker(self, index):
        try:
            while True:
                self._idle.put_nowait(index)
                self._wake.set()
                ticket = await self._mail[index].get()
                if ticket is None:
                    return
                await asyncio.create_task(self._execute(ticket), context=Context())
                # Job별 취소·추적 문맥과 자식 호출이 모두 끝난 뒤에만 다음 배정을 받는다.
                try:
                    released = await self.queue.release(ticket)
                except psycopg.OperationalError:
                    released = await self.queue.release(ticket)
                if not released and not await self.queue.released(ticket):
                    raise RuntimeError("unconfirmed worker release")
                del ticket
        except asyncio.CancelledError:
            self._errors.append(RuntimeError("worker cancelled"))
            self.stop()
            raise
        except Exception as exc:
            self._errors.append(exc)
            self.stop()

    async def _execute(self, ticket):
        entry = uuid4()
        try:
            assignment = await self.queue.enter(ticket, entry)
        except psycopg.OperationalError:
            assignment = await self.queue.enter(ticket, entry, reconcile=True)
        if not assignment:
            return
        spec, work = assignment

        async def check():
            await self.queue.check(ticket)

        async def model(ref):
            await self.queue.check(ticket, reference=("model_input", ref))
            result = await spec.model(work, ref)
            await self.queue.check(ticket, reference=("model_result", result))
            return result

        tool_claim = None

        def remember(claim):
            nonlocal tool_claim
            tool_claim = claim

        async def record_result(result):
            if not tool_claim:
                raise Rejected(409, "NOT_STARTED")
            try:
                await PersistentOperationStore(self.queue.pool).record_result(tool_claim, result)
            except (ActionConflict, ConnectionError):
                raise Rejected(409, "RESULT_UNCONFIRMED") from None

        access = Access(
            check,
            partial(start_tool, self.queue, ticket, on_claim=remember) if work.tool else None,
            model if spec.model and ticket.kind == "think" else None,
            start_change=partial(start_change, self.queue, ticket)
            if ticket.kind == "change" and not work.tool
            else None,
            record_tool_result=record_result if ticket.kind == "change" and work.tool else None,
            feature=partial(submit, self.queue, ticket)
            if ticket.kind in ("think", "read")
            and not work.tool
            and (spec.feature_read or isinstance(spec.memory_select, Service))
            else None,
        )

        async def invoke():
            try:
                await check()
                if ticket.kind == "verify":
                    return await spec.verify(work) if spec.verify else Unconfirmed()
                return await spec.execute(work, access)
            except JobFailure:
                return Failed()
            except Rejected as exc:
                if exc.code in {
                    "START_UNCONFIRMED",
                    "TOOL_UNCONFIRMED",
                    "CHANGE_UNAVAILABLE",
                    "RESULT_UNCONFIRMED",
                    "FEATURE_UNCONFIRMED",
                    "FEATURE_MISMATCH",
                    "FEATURE_CONFLICT",
                    "FEATURE_CLOSED",
                }:
                    return Unconfirmed()
                if exc.code in {
                    "STALE_TICKET",
                    "EXPIRED",
                    "FORBIDDEN",
                    "TOOL_EXPIRED",
                    "INVALID_ANSWER",
                    "ACTION_REQUIRED",
                    "ACTION_CHANGED",
                    "CHANGE_DENIED",
                    "RETRY_TARGETS",
                    "NOT_STARTED",
                }:
                    return Unconfirmed() if ticket.kind == "verify" else Failed()
                raise

        async with asyncio.TaskGroup() as group:
            job = group.create_task(invoke())
            self._active[ticket] = job
            try:
                while not job.done():
                    done, _ = await asyncio.wait({job}, timeout=10)
                    if done or ticket not in self._active:
                        break
                    if not await self.queue.renew(ticket):
                        self._interrupt(ticket)
                        break
            finally:
                self._active.pop(ticket, None)
        if job.cancelled():
            return

        async def settle(outcome):
            try:
                return await self.queue.settle(ticket, outcome)
            except psycopg.OperationalError:
                # 이전 커밋이면 settled 또는 현재 Job 조건에서 거부된다. 처리기는 다시 부르지 않는다.
                return await self.queue.settle(ticket, outcome)

        settled = await settle(job.result())
        if not settled and access.feature is not None:
            # 직접 응답을 채택한 처리기가 완료 대신 같은 대기로 끝났을 수 있다.
            # 아직 이 Worker의 구간인 경우에만 미확정으로 닫고 다음 배정을 받는다.
            await settle(Unconfirmed())
