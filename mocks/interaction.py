"""가상 참조와 주입한 시계만 사용하는 예약 전화 대역."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.contracts import Action, Scope, TimeWindow, ToolResult
from app.contracts.booking import (
    ApprovedCall,
    CallEvidence,
    CallRequirements,
    CallSupport,
)
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import (
    BlockReason,
    DispatchState,
    RecheckPolicy,
    ResourceReadError,
    same_action,
)


def _no_report(dispatch: DispatchState, reason: BlockReason | None = None) -> CallEvidence:
    return CallEvidence(
        dispatch=dispatch,
        report="pending" if dispatch == "sent" else "unavailable",
        reason=reason,
        target_match="unknown",
        effect="unknown",
        answer="unknown",
        alternatives=(),
    )


def _result(action: Action, evidence: CallEvidence) -> ToolResult:
    result = ToolResult(
        operation_id=action.operation_id,
        outcome=evidence.tool_outcome(),
        execution_confirmed=evidence.dispatch == "sent",
        data={"booking_call": evidence.model_dump(mode="json")},
    )
    CallEvidence.from_result(action, result)
    return result


@dataclass
class _Call:
    action: Action
    gate: DispatchGate
    evidence: CallEvidence
    entered_at: datetime | None = None
    recheck: RecheckPolicy | None = None
    attempts: int = 0
    last_read: datetime | None = None

    def has_budget(self, now: datetime, current: RecheckPolicy | None = None) -> bool:
        """원래 한도와 현재 한도 모두에서 다음 조회가 기한 안에 가능해야 한다."""
        if not self.recheck:
            return False
        original = self.recheck
        current = current or original
        deadline = min(original.available_until, current.available_until)
        interval = max(original.min_interval_seconds, current.min_interval_seconds)
        return (
            now < deadline
            and self.attempts < min(original.max_attempts, current.max_attempts)
            and (self.last_read is None or (deadline - self.last_read).total_seconds() > interval)
        )


class FakeBookingPhone:
    """한 소유자·제공자에서 사용한다. authorize가 등록 자료와 별도로 원래 승인 근거를 확인한다."""

    def __init__(
        self,
        scope: Scope,
        *,
        now: Callable[[], datetime],
        authorize: Callable[[Action], Awaitable[bool]],
    ):
        self.scope = scope
        self.now = now
        self.authorize = authorize
        self.dial_count = 0
        self.on_dial: Callable[[Action, datetime, CallSupport], None] | None = None
        self._fixtures: dict[
            CallRequirements, tuple[ApprovedCall, CallSupport, CallEvidence | None]
        ] = {}
        self._calls: dict[UUID, _Call] = {}
        self._reports: dict[str, UUID] = {}
        self._proofs: dict[str, tuple[UUID, int]] = {}

    def register(
        self, call: ApprovedCall, support: CallSupport, evidence: CallEvidence | None = None
    ) -> None:
        """가상 원본을 등록한다. 즉시 반환할 보고를 생략하면 발신 후 보고 대기 상태다."""
        self._fixtures[call.requirements] = call, support, evidence

    async def assess(self, scope: Scope, requirements: CallRequirements) -> CallSupport:
        if scope != self.scope or requirements not in self._fixtures:
            raise ResourceReadError("not_found")
        return self._fixtures[requirements][1]

    def _find(self, action: Action) -> _Call | None:
        if action.scope != self.scope:
            raise ResourceReadError("not_found")
        record = self._calls.get(action.operation_id)
        if record and not same_action(record.action, action):
            raise ActionConflict("원래 전화 작업과 일치하지 않습니다.")
        return record

    def _blocked(self, call: ApprovedCall, gate: DispatchGate, now: datetime) -> BlockReason | None:
        req = call.requirements
        fixture = self._fixtures.get(req)
        if not fixture or fixture[0] != call or gate.send_before != req.dial_before:
            return "denied"
        if not gate.allows(now):
            return "expired" if now >= gate.send_before else "stopped"
        if not fixture[1].allows(req, now):
            return "unsupported"
        return None

    async def _authorized(self, record: _Call) -> bool:
        try:
            return await self.authorize(record.action.model_copy(deep=True)) is True
        except ResourceReadError:
            return False

    async def invoke(self, action: Action, *, gate: DispatchGate) -> ToolResult:
        if self._find(action):
            raise ActionConflict("이미 진입한 전화는 recover로만 조회할 수 있습니다.")
        call = ApprovedCall.model_validate(action.arguments)
        # 첫 대기 전에 같은 P의 재진입을 막는다. 조회 도중에는 미발신으로 단정하지 않는다.
        record = _Call(action.model_copy(deep=True), gate, _no_report("unknown"))
        self._calls[action.operation_id] = record
        now = self.now()
        reason = self._blocked(call, gate, now)
        if reason is None:
            approved = await self._authorized(record)
            now = self.now()
            reason = self._blocked(call, gate, now) if approved else "denied"
        if reason:
            record.evidence = _no_report("not_sent", reason)
        else:
            _, support, injected = self._fixtures[call.requirements]
            record.recheck = support.recheck
            if injected is None or injected.dispatch != "not_sent":
                record.entered_at = now
                self.dial_count += 1
                # 결과 전달 전에 발신 당시의 조건을 독립적으로 평가할 수 있게 한다.
                if self.on_dial is not None:
                    self.on_dial(record.action.model_copy(deep=True), now, support)
            if injected and injected.report == "final":
                record.evidence = _no_report("sent")
                self.publish(record.action, injected)
            else:
                record.evidence = injected or _no_report("sent")
        return _result(record.action, record.evidence)

    async def can_confirm(
        self,
        action: Action,
        slot: TimeWindow,
        *,
        branch_ref: str,
        service_ref: str,
        target_ref: str | None,
    ) -> bool:
        """연결 후 상대와 구간을 확인한 직후의 가상 발화 검사. 시각은 발신 마감과 별개다."""
        record = self._find(action)
        if not record:
            return False
        call = ApprovedCall.model_validate(record.action.arguments)
        req = call.requirements
        if (
            req.confirm_before is None
            or (req.branch_ref, req.service_ref, req.target_ref)
            != (branch_ref, service_ref, target_ref)
            or not req.allows_window(slot)
        ):
            return False

        def ready() -> bool:
            fixture = self._fixtures.get(req)
            now = self.now()
            return (
                record.evidence.dispatch == "sent"
                and record.evidence.report == "pending"
                and record.gate.stopped() is False
                and fixture is not None
                and fixture[0] == call
                and fixture[1].allows(req, now, during_call=True)
                and record.has_budget(now, fixture[1].recheck)
            )

        # 신원·수신처를 다시 확인하는 동안 보고가 도착하거나 권한이 끝날 수 있다.
        return ready() and await self._authorized(record) and ready()

    def publish(self, action: Action, evidence: CallEvidence) -> None:
        """제공자 보고를 원래 발신과 대조한다. 승인 범위 밖에서 발생한 사실도 보존한다."""
        record = self._find(action)
        if (
            not record
            or record.entered_at is None
            or record.evidence.report == "unavailable"
            or evidence.report != "final"
            or evidence.operation_id != action.operation_id
        ):
            raise ActionConflict("이 전화에 최종 보고를 연결할 수 없습니다.")
        _result(action, evidence)
        if evidence.confirmed_at and not record.entered_at <= evidence.confirmed_at <= self.now():
            raise ActionConflict("확정 시각이 발신 진입부터 보고 관측까지의 구간 밖입니다.")
        owner = self._reports.get(evidence.report_ref)
        if owner and owner != action.operation_id:
            raise ActionConflict("이미 다른 전화에 연결한 보고입니다.")
        previous = record.evidence
        if previous.report == "final":
            if previous.report_ref != evidence.report_ref:
                raise ActionConflict("다른 통화 보고입니다.")
            if previous.report_version == evidence.report_version and previous != evidence:
                # 발신 사실은 두 보고에서 일치한다. 상충하는 업무 결과만 폐기한다.
                record.evidence = _no_report("sent").model_copy(update={"report": "unavailable"})
                return
            if previous.report_version >= evidence.report_version:
                return
        if proof := evidence.proof:
            identity = action.operation_id, evidence.report_version
            if self._proofs.setdefault(proof.evidence_ref, identity) != identity:
                raise ActionConflict("이미 다른 발신 또는 보고 버전에 사용한 기한 증명입니다.")
        self._reports[evidence.report_ref] = action.operation_id
        record.evidence = evidence

    async def recover(self, action: Action) -> ToolResult:
        record = self._find(action)
        if record is None:
            return _result(action, _no_report("unknown"))
        if policy := record.recheck:
            now = self.now()
            if not record.has_budget(now) or (
                record.last_read
                and (now - record.last_read).total_seconds() < policy.min_interval_seconds
            ):
                raise ResourceReadError("unavailable")
            record.last_read = now
            record.attempts += 1
        return _result(action, record.evidence)
