"""Hearts 발신 제안, 일회성 승인, 통화 상태와 업무 결과를 분리한다."""

import asyncio
import json
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.contracts import Action, Approval, ApprovalStatus, Scope
from app.integration.connectors.kat import (
    MAX_SECONDS,
    OUTCOMES,
    CallSpec,
    KatClient,
    KatError,
    Receipt,
)

FINAL = {"COMPLETED", "NO_ANSWER", "BUSY", "REJECTED", "CANCELED", "FAILED"}
POLL_SECONDS = 2.5
RESULT_GRACE_SECONDS = 5
CALL_WAIT_SECONDS = MAX_SECONDS + 120  # 발신 설정, 연결 대기 및 상태 조회 여유


async def require_phone(request: Request):
    if request.app.state.phone is None:
        raise HTTPException(404, "전화 기능이 설정되지 않았습니다.")


router = APIRouter(prefix="/phone-calls", tags=["전화 대행"], dependencies=[Depends(require_phone)])


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    operationId: UUID
    outcome: Literal[*OUTCOMES]
    summary: str = Field(min_length=1, max_length=2000)


class CallView(BaseModel):
    id: UUID
    approval: ApprovalStatus
    expires_at: datetime
    destination: str
    details: CallSpec
    status: str
    max_seconds: int = MAX_SECONDS
    reporting: bool
    end_reason: str | None = None
    result: Report | None = None
    error: str | None = None
    finished: bool


@dataclass
class Call:
    approval: Approval
    group: int | None = None
    agent: int | None = None
    receipt: Receipt | None = None
    report: Report | None = None
    history_id: str | None = None
    error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    waiting: bool = False

    def decide(self, status: ApprovalStatus):
        self.approval = self.approval.model_copy(update={"status": status})
        self.changed.set()

    async def wait_for_change(self, seconds: float) -> None:
        self.changed.clear()
        with suppress(TimeoutError):
            await asyncio.wait_for(self.changed.wait(), seconds)

    def expire(self):
        if (
            self.approval.status == ApprovalStatus.PENDING
            and datetime.now(UTC) >= self.approval.expires_at
        ):
            self.decide(ApprovalStatus.EXPIRED)

    @property
    def finished(self):
        return (
            self.approval.status in {ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED}
            or bool(self.receipt and self.receipt.status in FINAL)
            or self.error is not None
        )

    def view(self, client: KatClient):
        self.expire()
        receipt = self.receipt
        action = self.approval.action
        status = self.approval.status.value.upper()
        if self.error:
            status = "UNKNOWN" if self.agent else "SETUP_FAILED"
        if receipt:
            status = receipt.status
        spec = CallSpec.model_validate(action.arguments)
        return CallView(
            id=action.operation_id,
            approval=self.approval.status,
            expires_at=self.approval.expires_at,
            destination=spec.phone_number,
            details=spec,
            reporting=bool(client.settings.result_url),
            status=status,
            end_reason=receipt.endReason if receipt else None,
            finished=self.finished,
            result=self.report if receipt and receipt.callHistoryId == self.history_id else None,
            error=self.error,
        )


class PhoneService:
    """Playground 실행 기록과 같은 프로세스에서만 승인과 통화 기록을 보관한다."""

    def __init__(self, client: KatClient):
        self.client = client
        self.calls: dict[UUID, Call] = {}

    def prepare(self, scope: Scope, spec: CallSpec, task_id: UUID | None = None) -> CallView:
        if len(self.calls) >= 100:
            for key, call in self.calls.items():
                call.expire()
                if call.finished and not call.waiting:
                    del self.calls[key]
                    break
            else:
                raise HTTPException(429, "대기 중인 전화가 많습니다.")
        action = Action(
            operation_id=uuid4(),
            task_id=task_id or uuid4(),
            scope=scope,
            tool_name="make_phone_call",
            arguments=spec.model_dump(),
        )
        call = Call(
            Approval(
                approval_id=uuid4(),
                action=action,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        self.calls[action.operation_id] = call
        return call.view(self.client)

    def owned(self, scope: Scope, call_id: UUID) -> Call:
        call = self.calls.get(call_id)
        if not call or call.approval.action.scope != scope:
            raise HTTPException(404, "전화 요청이 없습니다.")
        return call

    async def decide(self, call: Call, approved: bool, details: CallSpec | None = None) -> CallView:
        async with call.lock:
            call.expire()
            if call.approval.status != ApprovalStatus.PENDING:
                raise HTTPException(409, "이미 처리했거나 만료된 요청입니다.")
            if details is not None:
                action = call.approval.action
                if not approved or details.phone_number != action.arguments["phone_number"]:
                    raise HTTPException(422, "발신할 때만 같은 번호의 초안을 확정할 수 있습니다.")
                # 대기 중인 Call과 operation_id는 유지하고 확정한 인자만 새로 저장한다.
                final = action.model_copy(update={"arguments": details.model_dump()})
                call.approval = call.approval.model_copy(update={"action": final})
            if not approved:
                call.decide(ApprovalStatus.REJECTED)
                return call.view(self.client)
            # 외부 작업 전 승인을 소진한다. 응답이 유실되어도 새 발신을 만들지 않는다.
            call.decide(ApprovalStatus.CONSUMED)
            action = call.approval.action
            try:
                call.group, channel, call.agent = await self.client.setup()
                call.receipt = await self.client.make_phone_call(
                    call.group,
                    channel,
                    call.agent,
                    action.operation_id,
                    CallSpec.model_validate(action.arguments),
                )
            except (KatError, KeyError, ValueError, TypeError) as exc:
                call.error = str(exc) if isinstance(exc, KatError) else "KAT 설정 응답 오류"
                if call.agent:
                    call.error += (
                        " 발신 여부는 KAT 세션에서 확인하세요. 자동으로 다시 걸지 않습니다."
                    )
            return call.view(self.client)

    async def refresh(self, call: Call, *, terminate: bool = False) -> CallView:
        async with call.lock:
            if terminate and not call.receipt:
                raise HTTPException(409, "발신된 통화가 없습니다.")
            if call.receipt and not call.finished:
                invoke = self.client.end_call if terminate else self.client.get_call_status
                try:
                    updated = await invoke(call.group, call.receipt.requestId)
                    if updated.requestId != call.receipt.requestId:
                        raise KatError("KAT 통화 ID 불일치")
                    call.receipt = updated
                    if call.finished:
                        call.changed.set()
                except KatError as exc:
                    raise HTTPException(502, str(exc)) from None
            return call.view(self.client)

    async def wait_for_result(self, call: Call) -> str:
        """한 번의 도구 호출을 유지한다. 승인과 통화 대기 중에는 잠금을 잡지 않는다."""
        call.waiting = True
        try:
            while call.approval.status == ApprovalStatus.PENDING:
                remaining = (call.approval.expires_at - datetime.now(UTC)).total_seconds()
                await call.wait_for_change(remaining)
                call.expire()

            if call.approval.status != ApprovalStatus.CONSUMED:
                # 거절·만료된 요청으로 후속 작업을 실행하지 않는다.
                raise asyncio.CancelledError

            # 화면을 닫아도 서버가 조회한다. 발신은 decide()에서만 한 번 수행한다.
            async with asyncio.timeout(CALL_WAIT_SECONDS):
                while not call.finished:
                    try:
                        await self.refresh(call)
                    except HTTPException as exc:
                        if exc.status_code != 502:
                            raise
                    if not call.finished:
                        await call.wait_for_change(POLL_SECONDS)

            view = call.view(self.client)
            if view.status == "COMPLETED" and view.reporting and not view.result:
                # 종료 상태가 결과 콜백보다 먼저 도착할 수 있다.
                await call.wait_for_change(RESULT_GRACE_SECONDS)
                view = call.view(self.client)
            report = view.result if view.status == "COMPLETED" else None
            return json.dumps(
                {
                    "details": view.details.model_dump(),
                    "status": view.status,
                    "outcome": report.outcome if report else "UNKNOWN",
                    "summary": report.summary if report else None,
                },
                ensure_ascii=False,
            )
        except TimeoutError:
            return json.dumps(
                {
                    "status": "TIMEOUT",
                    "outcome": "UNKNOWN",
                    "summary": None,
                    "details": call.approval.action.arguments,
                },
                ensure_ascii=False,
            )
        finally:
            call.waiting = False
            if call.approval.status == ApprovalStatus.PENDING:
                call.decide(ApprovalStatus.REJECTED)

    async def receive(self, request: Request):
        # KAT HTTP 도구는 웹훅 서명 대신 별도 Bearer 인증을 쓴다.
        secret = self.client.settings.result_secret
        if not secret or not secrets.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {secret}".encode()
        ):
            raise HTTPException(401, "결과 인증 실패")
        try:
            report = Report.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(400, "결과 형식 오류") from None
        call = self.calls.get(report.operationId)
        history = request.headers.get("x-zerocall-call-id")
        if (
            not call
            or not call.agent
            or not history
            or not request.headers.get("idempotency-key")
            or request.headers.get("x-zerocall-agent-id") != str(call.agent)
            or (
                call.receipt
                and call.receipt.callHistoryId
                and call.receipt.callHistoryId != history
            )
        ):
            raise HTTPException(404, "일치하는 통화가 없습니다.")
        if call.report and (call.report != report or call.history_id != history):
            raise HTTPException(409, "이미 결과를 받았습니다.")
        call.report = report
        call.history_id = history
        call.changed.set()
        return {"ok": True}


def proposal_tool(run):
    @tool
    async def prepare_phone_call(
        phone_number: str, objective: str, conditions: str = "", restrictions: str = ""
    ) -> str:
        """전화 승인과 통화 종료를 기다리고 통화 상태와 확인한 결과를 반환합니다.
        이 도구만 단독으로 호출한 뒤 결과를 보고 다음 작업을 판단하세요.
        받는 번호와 목적을 확인한 뒤 제안하세요. 전화번호를 추측하거나 다른 번호로 대체하지 마세요.
        """
        if run.phone_id is not None:
            return "이미 처리한 전화 요청입니다. 이전 결과를 사용하세요. 다시 발신하지 않습니다."
        try:
            spec = CallSpec(
                phone_number=phone_number,
                objective=objective,
                conditions=conditions,
                restrictions=restrictions,
            )
        except ValidationError:
            return "발신 가능한 국내 번호와 요청 내용을 사용자에게 다시 확인하세요."
        draft = run.phone.prepare(run.task.scope, spec, run.task.task_id)
        run.phone_id = draft.id
        run.notify_phone_approval(draft.id)
        return await run.phone.wait_for_result(run.phone.owned(run.task.scope, draft.id))

    return prepare_phone_call


class FinalDetails(CallSpec):
    # 수정본은 전체를 보낸다. 선택 항목을 비우려면 빈 문자열을 명시한다.
    conditions: str = Field(max_length=600)
    restrictions: str = Field(max_length=600)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool = Field(strict=True)
    details: FinalDetails | None = None


@router.post("", status_code=201)
async def prepare_call(spec: CallSpec, request: Request) -> CallView:
    return request.app.state.phone.prepare(request.state.scope, spec)


@router.post("/{call_id}/decision")
async def decide_call(call_id: UUID, body: Decision, request: Request) -> CallView:
    service = request.app.state.phone
    return await service.decide(
        service.owned(request.state.scope, call_id), body.approve, body.details
    )


@router.get("/{call_id}")
async def get_call_status(call_id: UUID, request: Request) -> CallView:
    service = request.app.state.phone
    return await service.refresh(service.owned(request.state.scope, call_id))


@router.post("/{call_id}/end")
async def end_call(call_id: UUID, request: Request) -> CallView:
    service = request.app.state.phone
    return await service.refresh(service.owned(request.state.scope, call_id), terminate=True)
