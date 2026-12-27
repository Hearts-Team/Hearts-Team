"""종료 행에 저장된 읽기 요청만 재개한다. 조회 중에는 저장소 잠금을 잡지 않는다."""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from app.contracts.operations import ResourceReadError

from .check_end import refresh_result
from .check_execution import reconcile_once
from .check_state import ClosedCheck
from .check_store import CheckConflict

if TYPE_CHECKING:
    from .check_requests import CheckRequests

logger = logging.getLogger(__name__)
_LEASE = timedelta(seconds=30)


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
        self._due: dict[UUID, datetime] = {}
        self._event = asyncio.Event()
        self._worker: asyncio.Task | None = None

    def start(self):
        self._worker = asyncio.create_task(self._loop())

    async def close(self):
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)

    def watch(self, closed: ClosedCheck):
        # 통화는 원래 발신부에서 조회한다. 일정은 실행권 저장소가 있는 기동에서만 예약한다.
        job = closed.recheck
        if (
            job
            and not job.stopped
            and (job.kind == "phone" or self.checks.providers.execution is not None)
        ):
            self._due[closed.run_id] = job.lease_until or job.next_at
            self._event.set()
        else:
            self._due.pop(closed.run_id, None)

    async def _loop(self):
        while True:
            self._event.clear()
            await self.drain_once()
            delay = None
            if self._due:
                delay = max(0, (min(self._due.values()) - self.now()).total_seconds())
            try:
                async with asyncio.timeout(delay):
                    await self._event.wait()
            except TimeoutError:
                pass

    async def drain_once(self):
        for run_id, due in tuple(self._due.items()):
            if due > self.now() or due != self._due.get(run_id):
                continue
            self._due.pop(run_id)
            try:
                await self._read(run_id)
            except Exception:
                # 조회 또는 저장 응답이 끊겨도 선점의 결과부터 대조한다.
                logger.warning("종료 결과 재조회 저장 미확정")
                self._due[run_id] = self.now() + timedelta(seconds=2)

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
        try:
            claimed = await self.checks.ledger.update_closed(closed, _claim)
            if claimed.recheck.stopped:
                return
            latest = await self._finish(claimed)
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

    async def _finish(self, claimed: ClosedCheck) -> ClosedCheck:
        update = phase = stopped = None
        try:
            timeout = (claimed.recheck.lease_until - self.now()).total_seconds()
            async with asyncio.timeout(timeout):
                if found := await reconcile_once(claimed, self.checks.providers):
                    update, phase = found
                    stopped = "verified"
        except ResourceReadError as exc:
            if exc.code in ("revoked", "not_found"):
                stopped = "revoked" if exc.code == "revoked" else "conflict"
        except ValueError:
            stopped = "conflict"
        except (TimeoutError, ConnectionError):
            pass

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
