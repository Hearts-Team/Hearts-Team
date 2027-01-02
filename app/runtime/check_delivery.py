"""저장된 승인·결과·해결 요청을 인계한다. 모델, 변경 도구, 기기 전송은 호출하지 않는다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from heapq import nsmallest
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, Field

from app.contracts import PushNotification, Scope
from app.contracts.interfaces import NotificationHandoff
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey, HandoffStatus, StaleProblem
from app.proactivity.store import Store

from .check_results import left_undone, project_result
from .check_state import ClosedCheck
from .checkpoint import RUNS

if TYPE_CHECKING:
    from .check_requests import CheckRequests

logger = logging.getLogger(__name__)
_ATTEMPTS = ("check_delivery",)
_RETRY = timedelta(seconds=5)
_MAX_SUBMISSIONS = 3
_MAX_DELIVERIES = 4
# 통화와 보고에 걸리는 시간보다 길다. 재조회가 이어지지 않아도 결과 알림을 이보다 미루지 않는다.
_CALL_LIMIT = timedelta(minutes=10)


@dataclass(frozen=True, kw_only=True)
class DeliveryProviders:
    handoff: NotificationHandoff
    resolve: Callable[[Scope, UUID], Awaitable[None]]
    resolved: Callable[[Scope, UUID], Awaitable[bool | None]] | None = None
    # 예약처와 말하지 못하고 끝낸 제안의 보류를 푼다. 같은 제안에 여러 번 불러도 결과가 같아야 한다.
    release: Callable[[Scope, UUID], Awaitable[None]] | None = None

    @classmethod
    def with_store(cls, *, handoff: NotificationHandoff, store: Store) -> "DeliveryProviders":
        """제안 저장소에서 원래 제안 한 건만 해결한다. 미발송 목록으로 접수를 추정하지 않는다."""

        async def resolved(scope, proposal_id):
            record = await asyncio.to_thread(store.get_proposal, scope, proposal_id)
            if (
                not record
                or record.proposal.proposal_id != proposal_id
                or (record.conflict and scope.account_id not in (None, record.conflict.account_id))
            ):
                raise StaleProblem
            return record.resolved_at is not None

        async def resolve(scope, proposal_id):
            if not await resolved(scope, proposal_id):
                changed = await asyncio.to_thread(store.resolve_proposal, scope, proposal_id)
                if not changed and not await resolved(scope, proposal_id):
                    raise StaleProblem

        async def release(scope, proposal_id):
            await asyncio.to_thread(store.release_proposal, scope, proposal_id)

        return cls(handoff=handoff, resolve=resolve, resolved=resolved, release=release)


class _Request(BaseModel, extra="forbid", frozen=True):
    scope: Scope
    run_id: UUID
    kind: Literal["approval", "result", "resolve", "release"]
    reference_id: UUID
    result_version: int | None = Field(default=None, strict=True, gt=0)
    expires_at: AwareDatetime

    @property
    def key(self) -> str:
        # 같은 R의 v2도 v1이 접수됐는지 먼저 대조하도록 같은 행에 직렬화한다.
        return f"{self.run_id}:{self.kind}:{self.reference_id}"


class _Attempt(BaseModel, extra="forbid", frozen=True):
    request: _Request
    attempt_id: UUID = Field(default_factory=uuid4)
    number: int = Field(strict=True, gt=0)
    status: Literal["dispatching", "accepted", "unknown", "not_accepted", "rejected"] = (
        "dispatching"
    )
    lookup_until: AwareDatetime
    retry_at: AwareDatetime


@dataclass(frozen=True)
class _ApprovalCheck:
    """최초 제출이면 None, 재제출이면 미접수가 확인된 시도의 ID다."""

    previous: UUID | None


class CheckDelivery:
    """실행 행의 요청을 원본으로 쓰고, 별도의 만료 행에 인계 시도만 기록한다."""

    def __init__(self, checks: "CheckRequests", provider: DeliveryProviders):
        self.checks = checks
        self.provider = provider
        self._ready = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._closed = False
        self._retry = False
        self._slots = asyncio.Semaphore(_MAX_DELIVERIES)

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._serve())
            self.wake()

    def wake(self) -> None:
        self._ready.set()

    async def close(self) -> None:
        self._closed = True
        if self._task:
            # 전송 도중 끊기면 dispatching을 유지한다. 다음 기동 때는 조회부터 한다.
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _serve(self) -> None:
        while not self._closed:
            try:
                delay = _RETRY.total_seconds() if self._retry else None
                await asyncio.wait_for(self._ready.wait(), timeout=delay)
            except TimeoutError:
                pass
            self._ready.clear()
            self._retry = False
            try:
                await self.drain_once()
            except Exception as exc:
                self._retry = True
                logger.warning("인계 요청 목록 확인 실패 (%s)", type(exc).__name__)

    def _call_in_progress(self, closed: ClosedCheck) -> bool:
        """통화가 끝나기를 기다리지 못하고 닫힌 실행인지 본다.

        발신 요청이나 통화 중에 사용자가 취소했거나 서버가 재시작한 경우다. 발신 접수를 확인하지
        못했어도 전화는 걸렸을 수 있으므로 같게 다룬다.
        """
        job = closed.recheck
        if not job or job.kind != "phone" or job.stopped:
            return False
        phone = closed.execution.phone
        # 실행을 닫기 전에 기다렸다 읽었으면 reads가 남는다. 같은 결과를 또 미루지 않는다.
        until = min(job.until, phone.entered_at + _CALL_LIMIT)
        return not phone.reads and self.checks.providers.now() < until

    def _requests(self, run_id: UUID, value: dict | None) -> list[_Request]:
        if not value or run_id in self.checks.ledger.quarantined:
            return []
        if "closed_check" in value:
            closed = ClosedCheck.model_validate(value["closed_check"])
            if closed.run_id != run_id or not closed.expires_at:
                return []
            requests = []
            push = closed.result_notice
            if self._call_in_progress(closed):
                # 벨이 울리는 동안 확인하지 못했다고 알리지 않는다. 재조회가 끝난 결과로 한 번 알린다.
                self._retry = True
            elif (
                push
                and push.kind == "result"
                and push.reference_id == run_id
                and push.expires_at <= closed.expires_at
            ):
                requests.append(
                    _Request(
                        scope=closed.scope,
                        run_id=run_id,
                        **push.model_dump(),
                        result_version=closed.result_version,
                    )
                )
            # 풀어 주는 요청은 종료 기록에 따로 적지 않는다. 옛 버전도 같은 기록을 읽을 수 있어야 한다.
            release = self.provider.release is not None and left_undone(closed)
            if closed.resolve or release:
                requests.append(
                    _Request(
                        scope=closed.scope,
                        run_id=run_id,
                        kind="resolve" if closed.resolve else "release",
                        reference_id=closed.proposal_id,
                        expires_at=closed.expires_at,
                    )
                )
            return requests

        # 활성 요청은 저장을 확인하고 공개한 현재 승인만 사용한다. 취소·폐기 중에는 보내지 않는다.
        run = self.checks.runs.get(run_id)
        if (
            not run
            or not value.get("waiting")
            or not run.check
            or not run.waiting
            or not run.approval
        ):
            return []
        if not run.booking_view:
            # 준비 상태를 다시 읽으면 그 사이 복구된 대기의 재검사 예약이 사라질 수 있다.
            if not (
                run._submission
                or run._cancellation
                or run._ending
                or run.expired
                or run.suspending
                or run.now() >= run.approval.expires_at
            ):
                run._checking_wait = True
                self._retry = True
            return []
        notice = run.check.approval_notice
        if (
            not notice
            or notice.scope != run.task.scope
            or notice.push.kind != "approval"
            or notice.push.reference_id != run.approval.approval_id
            or notice.push.expires_at != run.approval.expires_at
            or value.get("check") != run.check.model_dump(mode="json")
            or value.get("approval") != run.approval.model_dump(mode="json")
        ):
            return []
        return [_Request(scope=notice.scope, run_id=run_id, **notice.push.model_dump())]

    async def _pending(self) -> dict[UUID, tuple[datetime, UUID | int]]:
        """페이지 순서와 무관하게 마감을 비교한다. 실제 인계 시점에 원본을 다시 읽는다."""
        pending = {}
        offset = 0
        while not self._closed:
            page = await self.checks.storage.store.asearch(
                RUNS, limit=100, offset=offset, refresh_ttl=False
            )
            for item in page:
                try:
                    run_id = UUID(item.key)
                    if run_id in self.checks.ledger.quarantined:
                        continue
                    run = self.checks.runs.get(run_id)
                    if "closed_check" in item.value:
                        jobs = self._requests(run_id, item.value)
                        if jobs:
                            pending[run_id] = (
                                min(job.expires_at for job in jobs),
                                jobs[0].result_version or 0,
                            )
                    elif run and run.check and run.waiting and run.approval and not run._submission:
                        pending[run_id] = run.approval.expires_at, run.approval.approval_id
                except (ValueError, TypeError, AttributeError):
                    continue
            if len(page) < 100:
                break
            offset += len(page)
        return pending

    async def drain_once(self) -> None:
        """한 실행의 검증이나 인계를 기다리는 동안에도 다른 실행의 마감을 지킨다."""
        pending = await self._pending()
        active: dict[UUID, asyncio.Task] = {}
        processed: dict[UUID, UUID | int] = {}
        background = asyncio.current_task() is self._task
        rescan = False
        async with asyncio.TaskGroup() as workers:
            while not self._closed:
                if background and self._ready.is_set() and len(active) < _MAX_DELIVERIES:
                    self._ready.clear()
                    try:
                        pending = await self._pending()
                    except Exception as exc:
                        # 목록 갱신에 실패해도 이미 선점해 인계 중인 요청을 취소하지 않는다.
                        self._retry = True
                        logger.warning("인계 요청 목록 갱신 실패 (%s)", type(exc).__name__)
                    else:
                        # 계속 깨워도 같은 승인·결과가 뒤의 요청을 밀어내지 않는다.
                        # 같은 키로 미접수 대조가 필요할 수 있으므로 다음 차례에 다시 읽는다.
                        for run_id, version in processed.items():
                            if run_id in pending and pending[run_id][1] == version:
                                del pending[run_id]
                                rescan = True
                free = _MAX_DELIVERIES - len(active)
                ready = (run_id for run_id in pending if run_id not in active)
                for run_id in nsmallest(free, ready, key=lambda key: pending[key][0]):
                    processed[run_id] = pending.pop(run_id)[1]
                    active[run_id] = workers.create_task(self._deliver_run(run_id))
                if not active:
                    break
                waiting = set(active.values())
                wake = None
                if background and len(active) < _MAX_DELIVERIES:
                    # 스캔 뒤 도착한 승인·결과도 다른 실행의 지연이나 다음 재시도를 기다리지 않는다.
                    wake = workers.create_task(self._ready.wait())
                    waiting.add(wake)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                active = {key: task for key, task in active.items() if task not in done}
                if wake:
                    wake.cancel()
        if rescan:
            self.wake()

    async def _deliver_run(self, run_id: UUID) -> None:
        async with self._slots:
            try:
                if self._closed or run_id in self.checks.ledger.quarantined:
                    return
                body = await self.checks.ledger.body(run_id)
                if not body:
                    return
                run = self.checks.runs.get(run_id)
                if (
                    run
                    and run._checking_wait
                    and run.waiting
                    and run.approval
                    and not run._submission
                    and "closed_check" not in body
                ):
                    # 재기동 때 일시적으로 조회가 막힌 승인도 앱 접속 없이 복구한다.
                    async with asyncio.timeout(_RETRY.total_seconds()):
                        await self.checks._visible(run, body)
                for job in self._requests(run_id, body):
                    await self._deliver(job)
            except (ResourceReadError, TimeoutError, ConnectionError):
                self._retry = True
            except Exception as exc:
                self._retry = True
                logger.warning("인계 요청 확인 실패 (%s)", type(exc).__name__)

    async def _claim_pending(
        self, job: _Request, *, verified: _ApprovalCheck | None = None
    ) -> tuple[_Attempt, bool] | _ApprovalCheck | None:
        """승인 제출을 검증하는 동안에는 잠금과 전송 횟수를 쓰지 않는다."""
        ledger = self.checks.ledger
        handoff = self.provider.handoff
        async with ledger._transaction(f"delivery:{job.key}") as rows:
            body = await rows.get(RUNS, str(job.run_id))
            if job not in self._requests(job.run_id, body) or rows.now >= job.expires_at:
                return None
            raw = await rows.get(_ATTEMPTS, job.key)
            number = 1
            old = _Attempt.model_validate(raw) if raw is not None else None
            if old:
                original = old.request
                current = original == job
                if (
                    original.scope != job.scope
                    or original.key != job.key
                    or (not current and (job.result_version or 0) <= (original.result_version or 0))
                ):
                    return None
                if old.status in ("dispatching", "unknown"):
                    if rows.now >= old.lookup_until or (
                        job.kind == "resolve" and not self.provider.resolved
                    ):
                        return None
                    if (
                        old.status == "dispatching"
                        and (old.number > 1 or job.kind == "resolve")
                        and rows.now < old.retry_at
                    ):
                        # 처리 중에는 직전 시도의 미접수나 미해결 결과를 이번 응답으로 쓰지 않는다.
                        self._retry = True
                        return None
                    return old, True
                if old.status == "rejected" or (
                    old.status == "accepted" and (current or handoff.supports_updates is not True)
                ):
                    return None
                if current:
                    if old.number >= _MAX_SUBMISSIONS:
                        return None
                    if rows.now < old.retry_at:
                        self._retry = True
                        return None
                    number = old.number + 1
            until = min(job.expires_at, rows.run_until)
            if job.kind not in ("resolve", "release"):
                until = min(until, handoff.lookup_until)
            if rows.now >= until:
                return None
            if job.kind == "approval":
                # 접수 여부가 불명확하면 위에서 기존 키 조회만 반환한다.
                required = _ApprovalCheck(old.attempt_id if old else None)
                if verified != required:
                    return required
            attempt = _Attempt(
                request=job, number=number, lookup_until=until, retry_at=rows.now + _RETRY
            )
            await rows.put(
                _ATTEMPTS,
                job.key,
                attempt.model_dump(mode="json"),
                min(job.expires_at, rows.run_until),
                update=raw is not None,
            )
            return attempt, False

    async def _record_delivery(self, attempt: _Attempt, status: HandoffStatus) -> None:
        job = attempt.request
        async with self.checks.ledger._transaction(f"delivery:{job.key}") as rows:
            if not await rows.get(RUNS, str(job.run_id)):
                return
            raw = await rows.get(_ATTEMPTS, job.key)
            if not raw or rows.now >= job.expires_at:
                return
            saved = _Attempt.model_validate(raw)
            if (
                saved.attempt_id != attempt.attempt_id
                or saved.request != job
                or saved.status not in ("dispatching", "unknown")
            ):
                return
            updated = saved.model_copy(update={"status": status, "retry_at": rows.now + _RETRY})
            await rows.put(
                _ATTEMPTS,
                job.key,
                updated.model_dump(mode="json"),
                min(job.expires_at, rows.run_until),
                update=True,
            )
            if status in ("unknown", "not_accepted"):
                self._retry = True
            if status == "accepted" and job.kind == "result":
                self.wake()  # 전송 중 갱신된 버전이 있고 수신 측에서 지원할 때만 추가 인계한다.

    async def _handoff(self, attempt: _Attempt, lookup: bool) -> HandoffStatus:
        job = attempt.request
        if job.kind == "release":
            # 응답을 잃었으면 조회하지 않고 다시 푼다. 이미 풀었으면 바뀌는 것이 없다.
            await self.provider.release(job.scope, job.reference_id)
            return "accepted"
        if job.kind == "resolve":
            if lookup:
                result = await self.provider.resolved(job.scope, job.reference_id)
                if result is None:
                    return "unknown"
                return "accepted" if result else "not_accepted"
            await self.provider.resolve(job.scope, job.reference_id)
            return "accepted"
        key = HandoffKey(
            kind=job.kind, reference_id=job.reference_id, result_version=job.result_version
        )
        provider = self.provider.handoff
        if lookup:
            receipt = await provider.lookup(job.scope, key)
        else:
            push = PushNotification(
                kind=job.kind, reference_id=job.reference_id, expires_at=job.expires_at
            )
            receipt = await provider.submit(job.scope, push, result_version=key.result_version)
        if receipt.key != key or receipt.lookup_until < attempt.lookup_until:
            return "unknown"
        return receipt.status

    async def _deliver(self, job: _Request) -> None:
        try:
            claimed = await self._claim_pending(job)
            if isinstance(claimed, _ApprovalCheck):
                # 권한 회수·충돌 해소·후보 변경을 먼저 확인한다. 일시 장애는 전송 횟수를 쓰지 않는다.
                run = self.checks.runs.get(job.run_id)
                body = await self.checks.ledger.body(job.run_id)
                if not run or job not in self._requests(job.run_id, body):
                    return
                async with asyncio.timeout(_RETRY.total_seconds()):
                    if not await self.checks._visible(run, body):
                        return
                claimed = await self._claim_pending(job, verified=claimed)
                if isinstance(claimed, _ApprovalCheck):
                    self._retry = True
                    return
            if not claimed or self._closed:
                return
            attempt, lookup = claimed
            # 선점 거래 응답을 기다리는 동안 결정·취소·결과 갱신이 저장됐을 수 있다.
            body = await self.checks.ledger.body(job.run_id)
            if (
                job not in self._requests(job.run_id, body)
                or self.checks.providers.now() >= attempt.lookup_until
            ):
                if not lookup:
                    await self._record_delivery(attempt, "not_accepted")
                return
            if job.kind == "resolve":
                # 저장된 요청만으로 다른 제안을 닫지 않는다. 외부 호출 없이 원래 근거를 다시 대조한다.
                closed = ClosedCheck.model_validate(body["closed_check"])
                if not project_result(closed, closed.status, closed.reason).resolve:
                    await self._record_delivery(attempt, "rejected")
                    return
            try:
                async with asyncio.timeout(_RETRY.total_seconds()):
                    status = await self._handoff(attempt, lookup)
            except StaleProblem:
                status = "rejected"
            except Exception:
                status = "unknown"  # 응답 유실은 미접수를 뜻하지 않는다.
            await self._record_delivery(attempt, status)
        except Exception as exc:
            self._retry = True
            logger.warning("인계 상태 대조 실패 (%s)", type(exc).__name__)
