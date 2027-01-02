"""Playground 14-8-2. 모의 회선의 승인과 시계만 사용하고 실전화 서비스에 접근하지 않는다."""

import asyncio
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from langchain_core.tools import InjectedToolArg, tool
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from app.contracts import Action, Approval, ApprovalStatus, Scope, ToolOutcome, ToolResult
from app.contracts.interfaces import ActionConflict, ToolSpec
from app.core.config import RUNTIME_RETENTION_MINUTES
from app.core.worker import active_turn
from app.integration.connectors.kat import CallSpec
from app.interaction.phone import (
    CallView,
    Decision,
    Report,
    check_call,
    preview_call,
    revise_call,
)

from .queue.commands import Rejected
from .queue.jobs import JobQueue, policy
from .queue.resources import finish_mock_lines, reserve_phone
from .queue.store import one, owner
from .resume_turn import _resume

router = APIRouter(prefix="/runs/queue/phone", include_in_schema=False)
RULES = (
    "Playground 모의 전화 모드다. 전화 요청은 사용자가 준 국내 번호와 목적을 확인한 뒤 "
    "simulate_phone_call만 단독으로 제안한다. 다른 도구로 대신 연락하거나 예약하지 않는다. "
    "승인해도 실제 발신·문의·예약이 없으며 결과에는 반드시 모의 통화라고 명시한다. "
    "거절하거나 중지하면 다시 제안하지 않는다. 번호와 목적은 검색에 사용하지 않는다."
)
NOTICE = "모의 통화만 진행합니다. 실제 전화나 예약은 하지 않습니다."
SECONDS = 6


class Draft(BaseModel):
    approval: Approval
    login: UUID | None
    receipt: UUID | None = None


class SimulatedView(CallView):
    phone_route: Literal["14-8-2"] = "14-8-2"


def _prefix(scope: Scope):
    return f"mock_phone_v1.{scope.user_id}.{scope.assistant_id}"


async def _now(cur) -> datetime:
    return (await one(cur, "SELECT clock_timestamp() AS stamp"))["stamp"]


async def _load(cur, scope, login, key):
    row = await one(
        cur,
        """SELECT value FROM runtime.store WHERE prefix=%s AND key=%s
           AND expires_at>clock_timestamp() FOR UPDATE""",
        (_prefix(scope), str(key)),
    )
    if row:
        draft = Draft.model_validate(row["value"])
        action = draft.approval.action
        if (
            draft.login == login
            and action.scope == scope
            and action.operation_id == key
            and action.tool_name == "simulate_phone_call"
        ):
            return draft
    raise Rejected(404, "NOT_FOUND")


async def _save(cur, draft, *, new):
    action = draft.approval.action
    key = (_prefix(action.scope), str(action.operation_id))
    data = Jsonb(draft.model_dump(mode="json"))
    if new:
        await cur.execute(
            """INSERT INTO runtime.store(prefix,key,value,ttl_minutes,expires_at)
               VALUES (%s,%s,%s,%s,clock_timestamp()+make_interval(mins => %s))
               ON CONFLICT DO NOTHING""",
            (*key, data, RUNTIME_RETENTION_MINUTES, RUNTIME_RETENTION_MINUTES),
        )
    else:
        await cur.execute(
            """UPDATE runtime.store SET value=%s,updated_at=clock_timestamp(),
                   expires_at=clock_timestamp()+make_interval(mins => %s)
               WHERE prefix=%s AND key=%s AND expires_at>clock_timestamp()""",
            (data, RUNTIME_RETENTION_MINUTES, *key),
        )
    if not cur.rowcount:
        raise Rejected(409, "STALE_CALL")


async def _start(cur, draft, *, claim=None):
    approval = draft.approval
    action = approval.action
    await finish_mock_lines(cur)
    await reserve_phone(cur, action.scope, action.operation_id, approval.expires_at, claim_id=claim)
    draft.receipt = uuid4()
    draft.approval = approval.model_copy(update={"status": ApprovalStatus.CONSUMED})
    await cur.execute(
        """INSERT INTO runtime.rt_mock_line(call_id,receipt_id,report_at,end_at)
           VALUES (%s,%s,clock_timestamp()+interval '2 seconds',clock_timestamp()+make_interval(secs => %s))""",
        (action.operation_id, draft.receipt, SECONDS),
    )


async def _view(cur, draft, *, terminate=False):
    approval = draft.approval
    action = approval.action
    key = action.operation_id
    spec = CallSpec.model_validate(action.arguments)
    status = approval.status
    if status == ApprovalStatus.PENDING and approval.expires_at <= await _now(cur):
        status = ApprovalStatus.EXPIRED
    state = status.value.upper()
    result = ended = reason = None
    if terminate and not draft.receipt:
        raise Rejected(409, "NOT_STARTED")
    if draft.receipt:
        if terminate:
            await cur.execute(
                """UPDATE runtime.rt_mock_line SET cancelled=true,end_at=clock_timestamp()
                   WHERE call_id=%s AND receipt_id=%s AND end_at>clock_timestamp()""",
                (key, draft.receipt),
            )
        await finish_mock_lines(cur, call_id=key)
        line = await one(
            cur,
            """SELECT r.closed_at,r.proof_id,m.report_at,m.cancelled FROM runtime.rt_mock_line m
               JOIN runtime.rt_resource r USING(call_id)
               WHERE m.call_id=%s AND m.receipt_id=%s AND r.owner=%s AND r.operation_id=%s
                 AND r.started AND r.tool='phone'""",
            (key, draft.receipt, owner(action.scope), key),
        )
        if (
            not line
            or status != ApprovalStatus.CONSUMED
            or bool(line["closed_at"]) != bool(line["proof_id"])
        ):
            raise Rejected(503, "NO_RECEIPT")
        ended = line["closed_at"]
        state = "IN_PROGRESS"
        if ended and line["proof_id"]:
            if line["cancelled"]:
                state, reason = "CANCELED", "CUSTOMER_TERMINATED"
            else:
                state = "COMPLETED"
                if line["report_at"] <= ended:
                    result = Report(
                        operationId=key,
                        outcome="ANSWERED",
                        summary="모의 응답을 받았습니다. 실제 발신이나 예약은 없었습니다.",
                    )
    return SimulatedView(
        id=key,
        approval=status,
        expires_at=approval.expires_at,
        destination=spec.phone_number,
        details=spec,
        reporting=True,
        status=state,
        max_seconds=SECONDS,
        ended_at=ended,
        end_reason=reason,
        result=result,
        finished=state not in {"PENDING", "IN_PROGRESS"},
    )


class MockPhones:
    def __init__(self, jobs: JobQueue):
        self.jobs = jobs

    async def prepare(self, scope: Scope, login: UUID | None, spec: CallSpec) -> SimulatedView:
        async with self.jobs._request() as cur:
            await policy(cur)
            row = await one(
                cur,
                """SELECT count(*) AS total FROM runtime.store
                WHERE prefix=%s AND expires_at>clock_timestamp()""",
                (_prefix(scope),),
            )
            if row["total"] >= 100:
                raise Rejected(429, "LIMIT")
            draft = Draft(
                login=login,
                approval=Approval(
                    approval_id=uuid4(),
                    action=Action(
                        operation_id=uuid4(),
                        task_id=uuid4(),
                        scope=scope,
                        tool_name="simulate_phone_call",
                        arguments=spec.model_dump(),
                    ),
                    expires_at=await _now(cur) + timedelta(minutes=5),
                ),
            )
            await _save(cur, draft, new=True)
            return await _view(cur, draft)

    async def lookup(
        self,
        scope: Scope,
        login: UUID | None,
        key: UUID,
        *,
        decision: Decision | None = None,
        terminate: bool = False,
        original: Action | None = None,
    ) -> SimulatedView:
        async with self.jobs._request() as cur:
            if decision:
                await policy(cur)
            draft = await _load(cur, scope, login, key)
            approval = draft.approval
            if original and original != approval.action:
                raise ActionConflict("원래 승인과 다른 모의 전화입니다.")
            if decision:
                if approval.status != ApprovalStatus.PENDING or approval.expires_at <= await _now(
                    cur
                ):
                    raise Rejected(409, "STALE_CALL")
                if decision.edits is not None:
                    if not decision.approve:
                        raise Rejected(422, "INVALID_EDITS")
                    try:
                        edited = revise_call(approval.action.arguments, decision.edits)
                    except ValueError:
                        raise Rejected(422, "INVALID_EDITS") from None
                    action = approval.action.model_copy(update={"arguments": edited})
                    draft.approval = approval.model_copy(update={"action": action})
                if decision.approve:
                    await _start(cur, draft)
                else:
                    draft.approval = approval.model_copy(update={"status": ApprovalStatus.REJECTED})
                await _save(cur, draft, new=False)
            return await _view(cur, draft, terminate=terminate)

    async def begin_agent(self, action: Action, login: UUID | None, stopped: asyncio.Event):
        lease = active_turn.get()
        if not lease or lease.work.scope != action.scope:
            raise Rejected(409, "STALE_TICKET")
        await lease.check()
        async with self.jobs._request() as cur:
            await policy(cur)
            async with lease.transaction(connection=cur.connection) as (_, value):
                record = _resume(action.scope, value)
                approval = record.approval
                claim = lease.work.ticket.claim_id
                lease.require(
                    record.phone_route == "14-8-2"
                    and record.usage_key_id == login
                    and record.worker_claim == claim
                    and record.worker_operation == action.operation_id
                    and approval
                    and approval.status == ApprovalStatus.APPROVED
                    and approval.action == action
                    and action.tool_name == "simulate_phone_call"
                )
                draft = Draft(approval=approval, login=login)
                await _start(cur, draft, claim=claim)
                await _save(cur, draft, new=True)
                if stopped.is_set():
                    raise Rejected(409, "STOPPED")


def simulated_tool(turns, stopped: asyncio.Event, login: UUID | None) -> ToolSpec:
    async def recover(action):
        from .queued_turn import QueueUnavailable

        try:
            # 재기동 직후에는 새 요청을 받기 전에 기존 승인 결과를 복구할 수 있다.
            await turns.start()
            async with asyncio.timeout(SECONDS + 5):
                while True:
                    view = await turns.mock_phones.lookup(
                        action.scope, login, action.operation_id, original=action
                    )
                    if view.finished:
                        break
                    await asyncio.sleep(0.5)
        except (QueueUnavailable, Rejected, TimeoutError):
            return ToolResult(
                operation_id=action.operation_id,
                outcome=ToolOutcome.UNKNOWN,
                error="모의 통화 결과를 확인할 수 없습니다. 실제 발신은 없습니다.",
            )
        if view.result:
            outcome, summary = ToolOutcome.SUCCEEDED, view.result.summary
        elif view.status == "COMPLETED":
            outcome, summary = ToolOutcome.UNKNOWN, "모의 통화 종료. 보고 미확인. 실제 발신 없음."
        else:
            outcome, summary = ToolOutcome.FAILED, "모의 통화 중단. 실제 발신 없음."
        return ToolResult(
            operation_id=action.operation_id,
            outcome=outcome,
            execution_confirmed=True,
            data={"simulated": True, "status": view.status, "summary": summary},
        )

    @tool
    async def simulate_phone_call(
        phone_number: str,
        objective: str,
        conditions: str = "",
        restrictions: str = "",
        *,
        action: Annotated[Action, InjectedToolArg],
    ) -> ToolResult:
        """번호와 목적을 확인하고 사용자 승인 후 전화 과정을 모의합니다. 실제 발신·예약은 없습니다."""
        try:
            await turns.mock_phones.begin_agent(action, login, stopped)
        except Rejected as exc:
            if exc.code in ("PHONE_FULL", "TOOL_EXPIRED", "STOPPED", "STALE_TICKET"):
                return ToolResult(
                    operation_id=action.operation_id,
                    outcome=ToolOutcome.FAILED,
                    error="모의 회선 또는 실행 권한이 없어 모의 전화를 시작하지 않았습니다.",
                )
            # 시작 응답을 잃어도 원 통화만 확인한다.
        return await recover(action)

    return ToolSpec(
        tool=simulate_phone_call,
        display_name="모의 전화",
        needs_approval=True,
        prepare=check_call,
        revise=revise_call,
        preview=lambda action: preview_call(action).model_copy(
            update={
                "title": "모의 전화 초안",
                "notice": NOTICE + " 초안과 결과는 선택한 대화 모델에 전달됩니다.",
                "approve_label": "모의 통화 시작",
            }
        ),
        recover=recover,
        target_key=lambda args: args["phone_number"],
        retry_on_unknown=False,
        result_wait_seconds=2,
    )


async def _request(request, key=None, *, spec=None, **options):
    from .queued_turn import QueueUnavailable

    turns = request.state.storage.turns
    if request.state.scope.account_id is not None or "x-mobile-token" in request.headers:
        raise HTTPException(404, "Playground에서만 지원합니다.")
    if not turns:
        raise HTTPException(503, "7a 모의 전화를 사용할 수 없습니다.")
    try:
        await turns.start()
        scope, login = request.state.scope, getattr(request.state, "usage_key_id", None)
        if spec:
            return await turns.mock_phones.prepare(scope, login, spec)
        return await turns.mock_phones.lookup(scope, login, key, **options)
    except QueueUnavailable:
        raise HTTPException(503, "7a 모의 전화를 사용할 수 없습니다.") from None
    except Rejected as exc:
        raise HTTPException(
            exc.status,
            {
                404: "모의 통화를 찾을 수 없습니다.",
                409: "이미 처리됐거나 만료된 모의 통화입니다.",
                422: "모의 전화 수정 내용을 확인하세요.",
                429: "모의 전화 보관 한도에 도달했습니다.",
            }.get(exc.status, "모의 회선이나 상태를 확인할 수 없습니다."),
        ) from None


@router.post("", status_code=201)
async def prepare(spec: CallSpec, request: Request):
    return await _request(request, spec=spec)


@router.get("/{key}")
async def lookup(key: UUID, request: Request):
    return await _request(request, key)


@router.post("/{key}/decision")
async def decide(key: UUID, body: Decision, request: Request):
    return await _request(request, key, decision=body)


@router.post("/{key}/end")
async def end(key: UUID, request: Request):
    return await _request(request, key, terminate=True)
