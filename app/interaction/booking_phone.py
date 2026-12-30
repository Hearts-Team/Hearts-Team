"""본인이 저장한 수신처에 승인한 시간만 문의한다. 확정은 서버가 허용한 시험 번호에만 맡긴다."""

import asyncio
import hmac
import os
import secrets
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.contracts import (
    Action,
    Approval,
    ApprovalStatus,
    BookingApprovalView,
    BookingDecision,
    Scope,
    TimeWindow,
    ToolResult,
)
from app.contracts.booking import (
    ApprovedCall,
    CallEvidence,
    CallRequirements,
    CallSupport,
    DeadlineProof,
    TargetCandidate,
    TargetQuery,
    TargetRefs,
)
from app.contracts.interfaces import ActionConflict, BookingResources, DispatchGate
from app.contracts.operations import BlockReason, RecheckPolicy, ResourceReadError, same_action
from app.core.usage import log_phase
from app.integration.connectors.kat import CallSpec, KatError, normalize
from app.runtime.checks import overlaps

from .phone import (
    CALL_WAIT_SECONDS,
    FINAL,
    UNREACHED,
    Call,
    ConfirmReport,
    InquiryState,
    PhoneService,
)


def _pilot_numbers() -> set[str] | None:
    allowed = os.environ.get("HEARTS_BOOKING_INQUIRY_NUMBERS")
    if allowed is None:
        return None
    numbers = set()
    for part in allowed.split(","):
        # 확정 목록처럼 하이픈은 있어도 된다. 전화할 수 없는 번호는 어차피 맞는 곳이 없어 건너뛴다.
        with suppress(ValueError):
            numbers.add(normalize(part))
    return numbers


def allowed_destination(number: str, *, required: bool = False) -> bool:
    """An empty list always blocks calls. Checkup inquiries also require an explicit list."""
    allowed = _pilot_numbers()
    return not required if allowed is None else normalize(number) in allowed


@dataclass(frozen=True)
class _Binding:
    approval: Approval
    resource_id: str
    target: TargetCandidate
    dial_before: datetime


_ANSWERS = {
    "CONFIRMED": "answered",
    "ANSWERED": "answered",
    "ALTERNATIVE": "alternatives",
    "DECLINED": "declined",
    "NEEDS_USER": "needs_user",
    "UNKNOWN": "unknown",
}


def _facts(action: Action, record: Call) -> dict:
    """상대가 말한 것만 근거로 옮긴다. 승인 범위 안인지는 여기서 정하지 않는다."""
    report = record.report
    facts = {
        "report": "final",
        "operation_id": report.operationId,
        "report_ref": record.history_id,
        # 하나의 통화에는 불변 결과 한 건만 저장한다. 재전송은 새 버전이 아니다.
        "report_version": 1,
        "answer": _ANSWERS[report.outcome],
        "alternatives": report.alternatives,
    }
    if not isinstance(report, ConfirmReport):
        return facts
    facts["target_match"] = {"MATCHED": "same", "MISMATCHED": "different", "UNKNOWN": "unknown"}[
        report.booking
    ]
    # 보고가 서로 다르거나 통화가 정상으로 끝나지 않았으면 어느 답도 사실로 쓰지 않는다.
    unsettled = record.conflicting_outcome or record.receipt.status != "COMPLETED"
    if unsettled:
        facts |= {"answer": "unknown", "alternatives": ()}
    if "CONFIRMED" not in (report.outcome, record.conflicting_outcome):
        # 기존 예약이 그대로인지는 보고에 없다. 유지됐다고 하지 않고 모르는 것으로 둔다.
        return facts
    req = ApprovedCall.model_validate(action.arguments).requirements
    facts["effect"] = "rescheduled" if req.purpose == "reschedule" else "booked"
    if not unsettled:
        # 시각을 비우면 결과 판정이 성사로 보지 않고 예약처에 확인하라고 안내한다.
        facts |= {"start": report.start, "end": report.end}
    if record.received_at and record.received_at < req.confirm_before:
        # 확정한 순간은 알 수 없다. 기한 전에 보고를 받았다면 확정은 그보다 앞섰다.
        facts["proof"] = DeadlineProof(
            operation_id=report.operationId,
            report_ref=record.history_id,
            report_version=1,
            confirm_before=req.confirm_before,
            evidence_ref=f"received:{record.received_at.isoformat()}",
        )
    return facts


def _unreached(action: Action, record: Call) -> dict:
    """들은 답은 없지만, 연결되지 않은 전화로는 예약이 바뀔 수 없다는 것까지는 안다."""
    return {
        "report": "final",
        "operation_id": action.operation_id,
        "report_ref": str(record.receipt.requestId),
        "report_version": 1,
        "effect": "unchanged",
    }


def _result(
    action: Action,
    *,
    sent: bool | None = None,
    blocked: BlockReason | None = None,
    facts: dict | None = None,
) -> ToolResult:
    dispatch = "not_sent" if blocked else "sent" if sent else "unknown"
    evidence = CallEvidence.model_validate(
        {
            "dispatch": dispatch,
            "report": "pending" if sent else "unavailable",
            "reason": blocked,
            "target_match": "unknown",
            "effect": "unknown",
            "answer": "unknown",
            "alternatives": (),
        }
        | (facts or {})
    )
    result = ToolResult(
        operation_id=action.operation_id,
        outcome=evidence.tool_outcome(),
        execution_confirmed=dispatch == "sent",
        data={"booking_call": evidence.model_dump(mode="json")},
    )
    CallEvidence.from_result(action, result)
    return result


def _may_take(call: Call, old: CallRequirements, windows: tuple[TimeWindow, ...]) -> bool:
    """앞선 확정 전화가 잡았거나 잡을 수 있는 시간이 이번 희망 시간과 겹치는지 본다."""
    report = call.report
    taken = old.windows
    if isinstance(report, ConfirmReport) and report.start and not call.conflicting_outcome:
        # 새 예약은 끝나는 시각을 모를 수 있다. 그때는 시작한 순간만 겹치는지 본다.
        length = timedelta(minutes=old.duration_minutes or 1)
        taken = (TimeWindow(start=report.start, end=report.end or report.start + length),)
    return any(overlaps(slot, window) for slot in taken for window in windows)


def _conditions(req: CallRequirements) -> str:
    zone = ZoneInfo("Asia/Seoul")
    return "한국 시간, 종료 시각 제외. " + " / ".join(
        f"{w.start.astimezone(zone).isoformat()} ~ {w.end.astimezone(zone).isoformat()}"
        for w in req.windows
    )


def _spec(number: str, req: CallRequirements, target: TargetCandidate) -> CallSpec:
    # 자유 문구, 전화번호 원문, 계정 식별자와 본인 정보는 모델 입력에 사용하지 않는다.
    if req.mode == "inquire_only":
        objective = "예약 가능한 시간만 문의합니다."
        restrictions = "예약 확정·변경·취소와 개인정보 전달 금지"
    else:
        restrictions = "conditions 밖의 시간 확정, 예약 취소, 결제와 개인정보 전달 금지"
        objective = "새 예약 한 건을 잡습니다."
        if req.purpose == "reschedule":
            # 상대가 어떤 예약인지 찾으려면 기존 시각이 필요하다. 승인 문구에 알린다고 적는다.
            start = target.event.window.start.astimezone(ZoneInfo("Asia/Seoul")).isoformat()
            objective = f"{start}에 시작하는 기존 예약 한 건의 시간을 변경합니다."
        if req.duration_minutes:
            objective += f" 소요 시간은 {req.duration_minutes}분입니다."
    return CallSpec(
        phone_number=number,
        objective=objective,
        conditions=_conditions(req),
        restrictions=restrictions,
    )


class KatBookingPhone:
    """CheckInputs.phone과 ExecutionProviders.bind에 같은 객체와 그 bind를 연결한다.

    inquiry_numbers는 해당 소유자의 제안 원본에서 확인한 수신처만 포함한다.
    통화 중에 승인 범위를 벗어난 확정을 코드로 막을 수는 없다. 그래서 확정은 받는 사람을 아는
    시험 번호(KatSettings.confirm_numbers)에만 지원하고, 범위는 보고를 받은 뒤 다시 대조한다.
    목록은 선택지를 만들 때와 발신 직전에 각각 읽는다.
    """

    def __init__(
        self,
        service: PhoneService | None,
        owner: Scope,
        resources: BookingResources,
        *,
        inquiry_numbers: frozenset[str],
        checkup_only: bool = False,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.service = service
        self.owner = owner
        self.resources = resources
        self._checkup_only = checkup_only
        # 등록부에는 발신 시 원본과 일치하는지 확인할 비교값만 둔다.
        self._key = secrets.token_bytes(32)
        self._contacts = frozenset(
            self._tag(normalize(n))
            for n in inquiry_numbers
            if allowed_destination(n, required=checkup_only)
        )
        self.now = now
        self._bindings: dict[UUID, _Binding] = {}
        # 지원한다고 답해 승인 화면에 보여 준 요청. 재시작 전에 보여 준 것은 목록에 없다.
        self._offered: set[CallRequirements] = set()
        self.restored = False

    def _tag(self, number: str) -> bytes:
        return hmac.digest(self._key, number.encode(), "sha256")

    def _checkup_permitted(self, req: CallRequirements) -> bool:
        if not self._checkup_only:
            return True
        return req.mode == "inquire_only" and any(
            self._tag(number) in self._contacts for number in _pilot_numbers() or ()
        )

    def _can_confirm(self) -> bool:
        numbers = self.service.client.settings.confirm_numbers if self.service else ()
        return bool(self._contacts) and self._contacts <= {self._tag(n) for n in numbers}

    def held_by(
        self, refs: TargetRefs, windows: tuple[TimeWindow, ...]
    ) -> Literal["same", "other"] | None:
        """확정을 허용한 번호인데도 시간만 묻게 하는 앞선 전화가 같은 예약의 것인지, 다른 예약의 것인지."""
        if self._checkup_only or not self._can_confirm():
            return None
        return self._maybe_booked(refs, windows, others=True)

    def _maybe_booked(
        self,
        refs: TargetRefs | CallRequirements,
        windows: tuple[TimeWindow, ...],
        *,
        others: bool,
    ) -> Literal["same", "other"] | None:
        """다른 제안에서 건 확정 전화가 같은 예약이나 같은 시간을 이미 잡았을 수 있는지 확인한다.

        일정 글을 고치면 새 제안이 생겨 같은 예약을 두 번 잡을 수 있다. 다른 예약이어도 새로 잡은
        시각은 일정에 적지 않아 빈 시간으로 보인다. 통화 기록이 남아 있는 동안만 알 수 있다.
        others가 거짓이면 다른 예약은 보지 않는다.
        """
        for call in self.service.calls.values():
            action = call.approval.action
            if call.inquiry is None or action.scope != self.owner:
                continue
            if call.agent is None and (call.error or not call._lock.locked()):
                # 걸지 않고 끝났다. 잠금을 잡고 준비하는 중이면 곧 걸 전화이므로 함께 본다.
                continue
            old = ApprovedCall.model_validate(action.arguments).requirements
            if old.mode != "confirm_within_limits":
                continue
            same = old.service_ref == refs.service_ref
            if same:
                if old.contact_ref == refs.contact_ref:
                    continue
            elif not others or not _may_take(call, old, windows):
                continue
            if call.report:
                # 통화가 끊겼어도 확정했다는 보고가 있으면 예약됐을 수 있다.
                maybe = call.conflicting_outcome or call.report.outcome in ("CONFIRMED", "UNKNOWN")
            else:
                # 도중에 끊긴 전화는 이미 예약했을 수 있다. 연결되지 않은 전화만 예약하지 못했다고 본다.
                maybe = not (call.receipt and call.receipt.status in UNREACHED)
            if maybe:
                return "same" if same else "other"
        return None

    async def assess(self, scope: Scope, requirements: CallRequirements) -> CallSupport:
        # 열린 승인 화면은 다른 예약의 통화 때문에 닫지 않는다. 그 전화가 성사되지 않으면 이 화면으로
        # 처리할 수 있어야 한다. 시간이 겹치는지는 발신 직전에 다시 본다.
        shown = self.restored or requirements in self._offered
        support = self._support(scope, requirements, others=not shown)
        if support.status == "supported":
            self._offered.add(requirements)
        return support

    def _support(
        self, scope: Scope, requirements: CallRequirements, *, others: bool
    ) -> CallSupport:
        if scope != self.owner:
            raise ResourceReadError("not_found")
        settings = self.service.client.settings if self.service else None
        req = requirements
        confirm = req.mode == "confirm_within_limits"
        if not (
            self._contacts
            and settings
            and settings.result_url
            and settings.result_secret
            and self._checkup_permitted(req)
            and (
                not confirm
                or (self._can_confirm() and not self._maybe_booked(req, req.windows, others=others))
            )
            and not req.disclosure_fields
            and len(_conditions(req)) <= 600
        ):
            return CallSupport(
                status="unsupported", enforces=(), reports=(), valid_until=req.dial_before
            )
        return CallSupport(
            status="supported",
            valid_until=req.dial_before,
            enforces=("destination", "dial_deadline", "stop", "disclosure")
            + (("target", "whole_window", "confirm_deadline") if confirm else ("inquiry_only",)),
            reports=("dispatch", "answer")
            + (("target_match", "effect", "interval", "deadline_proof") if confirm else ()),
            recheck=RecheckPolicy(
                available_until=(req.confirm_before or req.dial_before)
                + timedelta(seconds=CALL_WAIT_SECONDS),
                min_interval_seconds=2,
                max_attempts=CALL_WAIT_SECONDS // 2,
            ),
        )

    def bind(
        self,
        action: Action,
        view: BookingApprovalView,
        decision: BookingDecision,
        *,
        decided_at: datetime,
        resource_id: str,
        target: TargetCandidate,
        previous_report: CallEvidence | None = None,
    ) -> bool:
        """Runtime이 저장한 결정과 최신 대상만 결합한다. 아직 전화번호는 조회하지 않는다."""
        now = self.now()
        self._bindings = {
            key: binding for key, binding in self._bindings.items() if binding.dial_before > now
        }
        call = ApprovedCall.model_validate(action.arguments)
        req = call.requirements
        if (
            self.service is None
            or action.scope != self.owner
            or action.expected_revision is not None
            or action.tool_name != "propose_booking"
            or view.reason == "alternative"
            or previous_report is not None
            or not self._checkup_permitted(req)
            or (req.mode != "inquire_only" and not self._can_confirm())
            or call.disclosures
            or not resource_id
            or not decided_at <= now < req.dial_before
            or not call.matches_choice(view, decision, decided_at=decided_at)
            or not target.matches_call(req)
            or view.approval.destination != target.destination
            or (
                self.owner.account_id is not None
                and target.refs.account_id not in (None, self.owner.account_id)
            )
            or action.operation_id in self.service.calls
            or action.operation_id in self._bindings
            or self.service.has_approval(decision.approval_id)
            or any(b.approval.approval_id == decision.approval_id for b in self._bindings.values())
        ):
            return False
        approval = Approval(
            approval_id=decision.approval_id,
            action=action.model_copy(deep=True),
            status=ApprovalStatus.CONSUMED,
            expires_at=view.approval.expires_at,
        )
        self._bindings[action.operation_id] = _Binding(
            approval, resource_id, target, req.dial_before
        )
        return True

    async def invoke(self, action: Action, *, gate: DispatchGate) -> ToolResult:
        if action.scope != self.owner:
            raise ResourceReadError("not_found")
        if self.service is None:
            return _result(action, blocked="unsupported")
        binding = self._bindings.get(action.operation_id)
        if action.operation_id in self.service.calls:
            raise ActionConflict("이미 진입한 전화입니다. 원래 통화만 조회하세요.")
        if binding is None or not same_action(binding.approval.action, action):
            return _result(action, blocked="denied")
        del self._bindings[action.operation_id]
        action = binding.approval.action
        req = ApprovedCall.model_validate(action.arguments).requirements
        support = self._support(self.owner, req, others=True)
        if not support.recheck:
            # 전화하지 못한 제안을 다시 확인하면, 그때 가능한 선택만 보여 준다.
            self._offered.discard(req)
            return _result(action, blocked="unsupported")
        if gate.send_before != req.dial_before:
            return _result(action, blocked="denied")
        if not gate.allows(self.now()):
            return _result(
                action, blocked="expired" if self.now() >= req.dial_before else "stopped"
            )

        # Runtime이 진입을 저장한 P를 한 번만 사용한다. 복구 경로에서는 여기로 돌아오지 않는다.
        record = await self.service._add(
            binding.approval, inquiry=InquiryState(recheck=support.recheck)
        )
        # 준비를 시작할 때부터 잠가, 동시에 승인한 다른 확정 전화가 같은 시간을 잡지 않게 한다.
        async with record._lock:
            if refused := await self.service.count_dial(action.scope):
                record.agent = None
                record.inquiry.blocked = "denied"
                record.error = refused
                await self.service._save(record)
                return _result(action, blocked="denied")
            with log_phase("phone_dial"):
                try:
                    budget = (req.dial_before - self.now()).total_seconds()
                    async with asyncio.timeout(min(30, max(0, budget))):
                        confirm = req.mode == "confirm_within_limits"
                        group, channel, agent = await self.service.client.setup(
                            inquiry_only=not confirm, confirm=confirm
                        )
                        record.group, record.agent = group, agent
                        await self.service._save(record)
                        destination = await self._destination(binding, req)
                except (KatError, KeyError, TypeError, ValueError, TimeoutError, ConnectionError):
                    return await self._block(record, "unsupported")
                except ResourceReadError as exc:
                    # 원본을 잠시 읽지 못한 것은 대상이 바뀐 것이 아니다. 어느 쪽이든 전화하지 않는다.
                    changed = exc.code in ("not_found", "revoked")
                    return await self._block(record, "target_changed" if changed else "unsupported")
                if destination is None:
                    return await self._block(record, "target_changed")
                spec, valid_until = destination

                # 발신 요청이 시작되면 실행 취소나 서버 종료 중에도 접수 ID까지 기록한다.
                async def send():
                    now = self.now()
                    if now >= valid_until or not support.allows(req, now):
                        return await self._block(record, "expired")
                    if not gate.allows(now):
                        return await self._block(record, "stopped")
                    if self._checkup_only and not allowed_destination(
                        spec.phone_number, required=True
                    ):
                        return await self._block(record, "target_changed")
                    try:
                        record.receipt = await self.service.client.make_phone_call(
                            group, channel, agent, action.operation_id, spec
                        )
                    except KatError:
                        record.error = "발신 접수 여부를 확인할 수 없습니다."
                    await self.service._save(record)
                    return _result(action, sent=record.receipt is not None)

                record._dialing = asyncio.create_task(send())
                try:
                    return await asyncio.shield(record._dialing)
                except asyncio.CancelledError:
                    await record._dialing
                    raise

    async def _block(self, record: Call, reason: BlockReason) -> ToolResult:
        record.agent = None
        record.inquiry.blocked = reason
        record.error = "발신 조건을 확인하지 못해 전화하지 않았습니다."
        await self.service._save(record)
        return _result(record.approval.action, blocked=reason)

    async def _destination(
        self, binding: _Binding, req: CallRequirements
    ) -> tuple[CallSpec, datetime] | None:
        target = binding.target
        refs = target.refs
        selected = self.owner.model_copy(
            update={"account_id": refs.account_id or self.owner.account_id}
        )
        inspected = await self.resources.inspect_target(
            selected,
            TargetQuery(
                resource_id=binding.resource_id,
                candidate_event_id=refs.event_id,
                previous=refs if target.relation == "same" else None,
            ),
        )
        if inspected.status != "unique" or inspected.candidates != (target,):
            return None
        contact = await self.resources.resolve_contact(
            self.owner, req.branch_ref, req.contact_ref, binding.approval.action.operation_id
        )
        number = normalize(contact.phone_number)
        if (
            (contact.branch_ref, contact.contact_ref) != (req.branch_ref, req.contact_ref)
            or (self._checkup_only and req.mode != "inquire_only")
            or not allowed_destination(number, required=self._checkup_only)
            or self._tag(number) not in self._contacts
            or inspected.checked_at > self.now()
        ):
            return None
        if req.mode != "inquire_only" and not self._can_confirm():
            # 승인한 뒤 목록에서 빠졌다. 문의로 바꿔 걸지 않고 전화하지 않는다.
            raise KatError("확정 전화를 허용한 번호가 아닙니다.")
        return _spec(number, req, target), inspected.valid_until

    async def recover(self, action: Action) -> ToolResult:
        if action.scope != self.owner:
            raise ResourceReadError("not_found")
        if self.service is None:
            raise ResourceReadError("unavailable")
        record = self.service.calls.get(action.operation_id)
        if not record:
            return _result(action)
        if record.inquiry is None or not same_action(record.approval.action, action):
            raise ActionConflict("원래 문의와 일치하지 않습니다.")
        try:
            async with record._lock:
                await self.service._require_live(record, check_report=True)
                state = record.inquiry
                if state.blocked:
                    return _result(action, blocked=state.blocked)
                if not record.receipt:
                    if record.agent is None and record.error:
                        # 발신 직전에 저장하는 agent가 없는 채로 다시 켜졌다. 걸지 않은 것이 확실하다.
                        return _result(action, blocked="stopped")
                    return _result(action)
                policy = state.recheck
                now = self.now()
                if (
                    now >= policy.available_until
                    or state.reads >= policy.max_attempts
                    or (
                        state.last_read
                        and (now - state.last_read).total_seconds() < policy.min_interval_seconds
                    )
                ):
                    raise ResourceReadError("unavailable")
                state.reads += 1
                state.last_read = now
                await self.service._save(record)
                await self.service._poll(record)
                receipt = record.receipt
                # 끊긴 통화라도 확정 전화의 보고가 있으면 예약됐을 수 있다. 미확인으로 묻어 두지 않는다.
                report = record.report
                readable = FINAL if isinstance(report, ConfirmReport) else {"COMPLETED"}
                if (
                    receipt.status in readable
                    and report is not None
                    and type(report) is record.report_type
                    and report.operationId == action.operation_id
                    and receipt.callHistoryId
                    and receipt.callHistoryId == record.history_id
                ):
                    return _result(action, sent=True, facts=_facts(action, record))
                if receipt.status in UNREACHED and not record.report:
                    return _result(action, sent=True, facts=_unreached(action, record))
                return _result(action, sent=True)
        except HTTPException as exc:
            if exc.status_code == 404:
                return _result(action)
            raise ResourceReadError("unavailable") from None
