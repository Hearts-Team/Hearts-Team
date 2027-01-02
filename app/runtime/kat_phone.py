"""Playground에서 선택한 실제 KAT 전화만 7a 회선을 사용한다."""

import asyncio
import logging
from contextvars import Context
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from app.contracts import ApprovalStatus
from app.core.worker import active_turn
from app.integration.connectors.kat import CallSpec
from app.interaction.phone import (
    FINAL,
    POLL_SECONDS,
    Call,
    CallView,
    Decision,
    LineOwner,
    PhoneService,
)

from .queue.commands import Rejected
from .queue.jobs import policy
from .queue.resources import finish_mock_lines, reserve_phone
from .queue.store import notify, one, owner
from .resume_turn import _resume

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/runs/queue/phone-kat", include_in_schema=False)


class KatView(CallView):
    phone_route: Literal["14-8-2-kat"] = "14-8-2-kat"


class KatLines:
    """승인과 업체 영수증은 PhoneService에만 둔다. 회선에는 번호와 내용을 복사하지 않는다."""

    def __init__(self, turns, service: PhoneService):
        self.turns = turns
        self.jobs = turns._jobs
        self.service = service
        self.watching: dict[UUID, asyncio.Task] = {}

    async def __aenter__(self):
        self.service.lines = self
        for call in self.service.calls.values():
            if call.line and call.approval.status == ApprovalStatus.CONSUMED:
                self.watch(call)
        return self

    async def __aexit__(self, *args):
        self.service.lines = None
        tasks = tuple(self.watching.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def reserve(self, call: Call) -> bool:
        action = call.approval.action
        lease = active_turn.get()
        if (
            call.approval.status != ApprovalStatus.CONSUMED
            or not call.line
            or action.tool_name != "make_phone_call"
            or action.scope.account_id is not None
            or call.line.chat != bool(lease)
            or (lease and lease.work.scope != action.scope)
            or (call._stopped and call._stopped.is_set())
        ):
            return False

        async def allocate(cur, expires, claim=None):
            await finish_mock_lines(cur)
            await reserve_phone(cur, action.scope, action.operation_id, expires, claim_id=claim)
            await cur.execute(
                """INSERT INTO runtime.rt_kat_line(call_id,reservation,allowed_until)
                   VALUES (%s,%s,LEAST(%s,clock_timestamp()+interval '5 minutes'))""",
                (action.operation_id, call.approval.approval_id, expires),
            )

        try:
            await self.turns.start()
            if lease:
                await lease.check()
            async with self.jobs._request() as cur:
                await policy(cur)
                if not lease:
                    await allocate(cur, call.approval.expires_at)
                else:
                    async with lease.transaction(connection=cur.connection) as (_, value):
                        record = _resume(action.scope, value)
                        approval = record.approval
                        claim = lease.work.ticket.claim_id
                        lease.require(
                            record.phone_route == "14-8-2-kat"
                            and record.usage_key_id == call.line.login
                            and record.worker_claim == claim
                            and record.worker_operation == action.operation_id
                            and approval
                            and approval.status == ApprovalStatus.APPROVED
                            and approval.action == action
                        )
                        # 후속 턴은 승인과 같은 거래에서 생성된다. 배정을 기다린 만큼
                        # 발신 기한을 다시 늘리지 않는다.
                        task = await one(
                            cur,
                            """SELECT created_at+interval '5 minutes' AS deadline
                            FROM runtime.rt_task WHERE task_id=%s""",
                            (lease.work.task_id,),
                        )
                        await allocate(cur, min(approval.expires_at, task["deadline"]), claim)
            return True
        except Exception as exc:
            logger.warning("KAT 회선 배정 중단 (%s)", type(exc).__name__)
            return False

    @staticmethod
    async def _lock_line(cur, call: Call):
        # 새 자리 배정은 reserve의 공통 정책 잠금으로 직렬화한다. 이미 배정한 통화의
        # 진입과 반납은 같은 두 행에서만 경합한다. 반납 커밋 전에는 한도에 계속 잡힌다.
        action = call.approval.action
        return await one(
            cur,
            """SELECT r.claim_id, k.entered_at
               FROM runtime.rt_resource r JOIN runtime.rt_kat_line k USING(call_id)
               WHERE r.call_id=%s AND k.reservation=%s AND r.owner=%s
                 AND r.operation_id=k.call_id AND r.started
                 AND r.tool='phone' AND r.closed_at IS NULL
               FOR UPDATE OF r,k""",
            (action.operation_id, call.approval.approval_id, owner(action.scope)),
        )

    async def enter(self, call: Call) -> bool:
        # 설정 도중 기한이 지나거나 회선을 잃으면 실제 전송에 진입하지 않는다.
        action = call.approval.action
        lease = active_turn.get()
        try:
            async with self.jobs._request() as cur:
                line = await self._lock_line(cur, call)
                if not line or line["claim_id"] != (lease.work.ticket.claim_id if lease else None):
                    return False
                # 행 잠금을 기다린 시간까지 포함해 진입 기한을 다시 확인한다.
                await cur.execute(
                    """UPDATE runtime.rt_kat_line k SET entered_at=clock_timestamp()
                       WHERE k.call_id=%s
                         AND k.entered_at IS NULL AND k.allowed_until>clock_timestamp()""",
                    (action.operation_id,),
                )
                return cur.rowcount == 1
        except Rejected:
            return False

    async def release(self, call: Call):
        # 보고만 수신했거나 발신 응답을 잃은 경우에는 반납하지 않는다.
        # 준비 중 재시작이면 agent만 저장돼 있을 수 있다. DB에 발신 진입 근거가
        # 하나라도 있으면 영수증 없는 통화를 시간이나 보고만으로 해제하지 않는다.
        confirmed = self.ended(call)
        if not confirmed and (call.receipt or not call.error):
            return
        await self.turns.start()
        action = call.approval.action
        async with self.jobs._request() as cur:
            line = await self._lock_line(cur, call)
            if not line or (not confirmed and line["entered_at"] is not None):
                return
            await cur.execute(
                """UPDATE runtime.rt_resource r SET proof_id=gen_random_uuid(),closed_at=clock_timestamp()
                   WHERE r.call_id=%s AND r.closed_at IS NULL""",
                (action.operation_id,),
            )
            if cur.rowcount:
                await notify(cur)

    @staticmethod
    def ended(call):
        if call.receipt:
            return call.receipt.status in FINAL
        return call.error is not None and call.agent is None

    async def saved(self, call: Call):
        if self.ended(call):
            try:
                await self.release(call)
                return
            except Exception as exc:
                logger.warning("KAT 회선 반납 재확인 (%s)", type(exc).__name__)
        elif not call.receipt:
            return
        self.watch(call)

    def watch(self, call: Call, *, persist=False):
        # 화면·Worker가 종료돼도 원 영수증으로 상태만 조회한다. 실행권은 상속하지 않는다.
        key = call.approval.action.operation_id
        if key not in self.watching:
            self.watching[key] = asyncio.create_task(self._follow(call, persist), context=Context())

    async def _follow(self, call: Call, persist):
        key = call.approval.action.operation_id
        try:
            while self.service.calls.get(key) is call:
                try:
                    async with call._lock:
                        if persist:
                            await self.service._require_live(call, check_report=True)
                            await self.service._save(call)
                            persist = False
                        if self.ended(call) or not call.receipt:
                            await self.release(call)
                            return
                    if not call._waiting:
                        await self.service.refresh(call)
                except Exception as exc:
                    logger.warning("KAT 원 통화 재확인 (%s)", type(exc).__name__)
                await asyncio.sleep(POLL_SECONDS)
        finally:
            self.watching.pop(key, None)


def _service(request: Request) -> PhoneService:
    if request.state.scope.account_id is not None or "x-mobile-token" in request.headers:
        raise HTTPException(404, "Playground에서만 지원합니다.")
    service = request.app.state.phone
    if not service or not service.lines:
        raise HTTPException(503, "7a 실제 KAT 전화를 사용할 수 없습니다.")
    return service


def _owned(request, key):
    return _service(request).owned(
        request.state.scope, key, managed=True, login=getattr(request.state, "usage_key_id", None)
    )


def _view(view: CallView):
    return KatView.model_validate(view.model_dump())


@router.post("", status_code=201)
async def prepare(spec: CallSpec, request: Request):
    line = LineOwner(login=getattr(request.state, "usage_key_id", None), chat=False)
    return _view(await _service(request).prepare(request.state.scope, spec, line=line))


@router.post("/{key}/decision")
async def decide(key: UUID, body: Decision, request: Request):
    call = _owned(request, key)
    if call.line.chat:
        raise HTTPException(409, "원래 대화에서 승인하세요.")
    return _view(await _service(request).decide(call, body.approve, body.edits))


@router.get("/{key}")
async def lookup(key: UUID, request: Request):
    call = _owned(request, key)
    service = _service(request)
    if call._waiting:
        await service._require_live(call)
        return _view(call.view(service.client))
    return _view(await service.refresh(call))


@router.post("/{key}/end")
async def end(key: UUID, request: Request):
    return _view(await _service(request).refresh(_owned(request, key), terminate=True))
