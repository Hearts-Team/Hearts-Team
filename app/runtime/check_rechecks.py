"""종료 후 재조회와 실행 자리를 반환한 통화의 읽기 전용 조회 한도를 관리한다."""

import asyncio
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta
from heapq import nsmallest
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem

from .check_end import refresh_result
from .check_execution import reconcile_once
from .check_state import ClosedCheck, RevokedProblem
from .check_store import CheckConflict
from .checks import ProposalNotRegistered

if TYPE_CHECKING:
    from .check_registry import ProposalKey
    from .check_requests import CheckInputs, CheckRequests

logger = logging.getLogger(__name__)
_LEASE = timedelta(seconds=30)
_MAX_READS = 4
_READ_ERRORS = (ResourceReadError, StaleProblem, ValueError, TimeoutError, ConnectionError)


def _stop_reason(exc: Exception) -> str | None:
    """입력 조회와 실제 결과 조회 모두 같은 중단·재시도 정책을 적용한다."""
    if isinstance(exc, ResourceReadError):
        return {"revoked": "revoked", "not_found": "conflict"}.get(exc.code)
    if isinstance(exc, RevokedProblem):
        return "revoked"
    return "conflict" if isinstance(exc, (StaleProblem, ValueError)) else None


def _claim(old: ClosedCheck, now: datetime) -> ClosedCheck:
    job = old.recheck
    if not job or job.stopped or now < (job.lease_until or job.next_at):
        raise CheckConflict
    policy = getattr(old.execution, job.kind).recheck
    if now >= job.until or job.attempts >= policy.max_attempts:
        changes = {
            "attempt_id": None,
            "lease_until": None,
            "stopped": "expired" if now >= job.until else "exhausted",
        }
    else:
        changes = {
            "attempt_id": uuid4(),
            "attempts": job.attempts + 1,
            "lease_until": min(
                job.until, now + max(_LEASE, timedelta(seconds=policy.min_interval_seconds))
            ),
        }
    return old.model_copy(update={"recheck": job.model_copy(update=changes)})


class CheckRechecks:
    def __init__(self, checks: "CheckRequests"):
        self.checks = checks
        self.now = checks.providers.now
        self._due: dict[UUID, tuple[datetime, datetime]] = {}
        self._active: dict[UUID, asyncio.Task] = {}
        self._pending_reads = 0
        self._sources: dict[UUID, tuple["ProposalKey", datetime]] = {}
        self._event = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._closed = False

    def start(self):
        if self._worker is None and not self._closed:
            self._worker = asyncio.create_task(self._loop())

    async def close(self):
        self._closed = True
        tasks = list(self._active.values())
        if self._worker:
            tasks.append(self._worker)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._active.clear()

    def retained_proposals(self, now: datetime) -> set["ProposalKey"]:
        # 선점한 작업은 _due에서 빠져도 읽기와 결과 저장이 끝날 때까지 유지한다.
        for run_id, (_, until) in tuple(self._sources.items()):
            if now >= until and run_id not in self._active:
                del self._sources[run_id]
        return {key for key, _ in self._sources.values()}

    def watch(self, closed: ClosedCheck):
        # 통화는 원래 발신부에서 조회한다. 일정은 실행권 저장소가 있는 기동에서만 예약한다.
        job = closed.recheck
        if job and not job.stopped:
            self._sources[closed.run_id] = (closed.scope, closed.proposal_id), job.until
        else:
            self._sources.pop(closed.run_id, None)
        if (
            job
            and not job.stopped
            and (job.kind == "phone" or self.checks.providers.execution is not None)
        ):
            self._due[closed.run_id] = job.lease_until or job.next_at, job.until
            self._event.set()
        else:
            self._due.pop(closed.run_id, None)

    async def _loop(self):
        while not self._closed:
            self._event.clear()
            delay = self._schedule()
            try:
                async with asyncio.timeout(delay):
                    await self._event.wait()
            except TimeoutError:
                pass

    @property
    def _free(self) -> int:
        return _MAX_READS - len(self._active) - self._pending_reads

    @contextmanager
    def pending_read(self):
        """실행 자리가 없으면 빈 조회 자리만 쓴다. 없으면 종료 후 재조회에 맡긴다."""
        if self._closed or self._free <= 0:
            yield False
            return
        self._pending_reads += 1
        try:
            yield True
        finally:
            self._pending_reads -= 1
            self._event.set()

    def _schedule(self) -> float | None:
        """다른 조회가 끝나기 전에도 새로 도착하거나 예정 시각이 된 작업을 받는다."""
        if self._closed or self._free <= 0:
            return None
        now = self.now()
        ready = (
            (until, due, run_id)
            for run_id, (due, until) in self._due.items()
            if due <= now and run_id not in self._active
        )
        for until, _, run_id in nsmallest(self._free, ready):
            del self._due[run_id]
            self._active[run_id] = asyncio.create_task(self._read_one(run_id, until))
            if self._free <= 0:
                return None
        return min(
            ((due - now).total_seconds() for due, _ in self._due.values() if due > now),
            default=None,
        )

    async def drain_once(self):
        """직접 호출한 경우 현재 조회할 수 있는 작업의 결과까지 기다린다."""
        while not self._closed:
            self._schedule()
            if not self._active:
                return
            await asyncio.wait(self._active.values(), return_when=asyncio.FIRST_COMPLETED)

    async def _read_one(self, run_id: UUID, until: datetime):
        try:
            await self._read(run_id)
        except asyncio.CancelledError:
            # 제공자의 자체 취소는 서버 중단이 아니다. 저장된 선점을 먼저 대조하고
            # 기존 기한과 횟수 안에서만 재개한다. 외부에서 요청한 취소는 전파한다.
            if not self._closed:
                self._due.setdefault(run_id, (self.now() + timedelta(seconds=2), until))
            if self._closed or asyncio.current_task().cancelling():
                raise
        except Exception:
            # 조회 또는 저장 응답이 끊겨도 다음 차례에는 선점의 결과부터 대조한다.
            logger.warning("종료 결과 재조회 저장 미확정")
            self._due.setdefault(run_id, (self.now() + timedelta(seconds=2), until))
        finally:
            self._active.pop(run_id)
            if run_id not in self._due:
                self._sources.pop(run_id, None)
            self._event.set()

    async def _load(self, run_id: UUID):
        if run_id in self.checks.ledger.quarantined:
            return None
        body = await self.checks.ledger.body(run_id)
        if not body or "closed_check" not in body:
            return None
        return ClosedCheck.model_validate(body["closed_check"])

    async def _read(self, run_id: UUID):
        closed = await self._load(run_id)
        if not closed or not (job := closed.recheck):
            return
        if job.stopped:
            # 갱신 저장 응답과 즉시 대조가 모두 끊겼어도 인계 요청을 놓치지 않는다.
            self.checks.on_result(closed)
            return
        if self.now() < (job.lease_until or job.next_at):
            self.watch(closed)
            return
        # 등록 지연은 원본 소실이 아니다. 개별 조회를 선점하기 전에 입력을 고정하고
        # 원래 마감이 지나면 제공자가 없어도 저장소에서 만료를 확정한다.
        inputs = stopped = None
        if self.now() < job.until:
            try:
                inputs = await self.checks.providers.prepared(
                    closed.scope, closed.proposal_id, restoring=True
                )
            except ProposalNotRegistered:
                due = min(job.until, self.now() + timedelta(seconds=2))
                self._due[run_id] = due, job.until
                return
            except Exception as exc:
                # 아직 등록되지 않은 경우에만 조회 횟수를 쓰지 않는다.
                if not isinstance(exc, _READ_ERRORS):
                    logger.warning("재조회 입력 확인 실패 (%s)", type(exc).__name__)
                stopped = _stop_reason(exc)
        try:
            claimed = await self.checks.ledger.update_closed(closed, _claim)
            if claimed.recheck.stopped:
                return
            latest = await self._finish(claimed, inputs, stopped)
        except Exception:
            # 커밋 응답 유실·다른 인스턴스와의 경합. 새 선점 없이 조회를 반복하지 않는다.
            latest = await self._load(run_id)
            if not latest:
                return
            if latest == closed:
                raise
        if latest.result_version > closed.result_version:
            self.checks.on_result(latest)
        else:
            self.watch(latest)

    async def _finish(
        self, claimed: ClosedCheck, inputs: "CheckInputs | None", stopped: str | None
    ) -> ClosedCheck:
        update = phase = None
        if inputs is not None:
            try:
                # 개별 읽기는 선점 기한 안에서 제한한다. 실행권의 검증 저장은 취소하지 않는다.
                if found := await reconcile_once(claimed, self.checks.providers, inputs):
                    update, phase = found
                    stopped = "verified"
            except _READ_ERRORS as exc:
                stopped = _stop_reason(exc)

        def commit(old, now):
            job = old.recheck
            if now >= job.lease_until:
                raise CheckConflict
            policy = getattr(old.execution, job.kind).recheck
            next_at = min(job.until, now + timedelta(seconds=policy.min_interval_seconds))
            done = stopped or ("exhausted" if job.attempts >= policy.max_attempts else None)
            job = job.model_copy(
                update={
                    "next_at": next_at,
                    "attempt_id": None,
                    "lease_until": None,
                    "stopped": done,
                }
            )
            if update:
                return refresh_result(old, update, job)
            return old.model_copy(update={"recheck": job})

        try:
            return await self.checks.ledger.update_closed(claimed, commit, phone_phase=phase)
        except CheckConflict:
            if not phase:
                raise
            # 더 새로운 P의 대상 이력은 건드리지 않는다. R 자체도 바뀌었으면 이 저장도 거절된다.
            update, stopped = None, "conflict"
            return await self.checks.ledger.update_closed(claimed, commit)
