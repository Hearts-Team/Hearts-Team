"""원본 버전이 있는 단일 선택 설정을 흉내 낸다. 외부 요청은 보내지 않는다."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID, uuid4

from app.contracts import Action, Scope, ToolOutcome, ToolResult, Verdict, Verification
from app.contracts.interfaces import ActionConflict, DispatchGate
from app.contracts.operations import BlockReason, ChangeDispatch, ResourceReadError, same_action
from app.contracts.settings import SettingChoice, SettingSnapshot


class FakeSettings:
    def __init__(self, snapshot: SettingSnapshot, *, now: Callable[[], datetime]):
        self.snapshot = snapshot
        self.now = now
        self.can_write = True
        self.before_send: Callable[[], Awaitable[None]] | None = None
        self.lose_response = False
        self.offline = False
        self.update_calls = 0
        self.verify_calls = 0
        self._sent: dict[UUID, tuple[Action, SettingSnapshot]] = {}

    def _check_access(self, scope: Scope, target_ref: str) -> None:
        if scope != self.snapshot.scope or target_ref != self.snapshot.target_ref:
            raise ResourceReadError("not_found")
        if not self.can_write:
            raise ResourceReadError("revoked")

    async def inspect_target(self, scope: Scope, query: str) -> SettingSnapshot:
        self._check_access(scope, query)
        if self.offline or self.now() >= self.snapshot.valid_until:
            raise ResourceReadError("unavailable")
        return self.snapshot

    async def update_guarded(
        self, action: Action, *, expected_target_ref: str, gate: DispatchGate
    ) -> ChangeDispatch:
        def reject_replay() -> None:
            if action.operation_id in self._sent:
                raise ActionConflict("이미 전송한 설정 변경은 원본만 조회할 수 있습니다.")

        def blocked(reason: BlockReason) -> ChangeDispatch:
            return ChangeDispatch(
                dispatch="not_sent",
                reason=reason,
                result=ToolResult(operation_id=action.operation_id, outcome=ToolOutcome.FAILED),
            )

        reject_replay()
        original = action.model_copy(deep=True)
        choice = SettingChoice.model_validate(original.arguments)
        initial = self.snapshot
        if original.scope != initial.scope or not self.can_write:
            return blocked("denied")
        if choice.target_ref != expected_target_ref or expected_target_ref != initial.target_ref:
            return blocked("target_changed")
        if self.before_send:
            await self.before_send()
            # 대기 중 먼저 전송된 작업을 미전송으로 덮어쓰지 않는다.
            reject_replay()
        if not self.can_write or self.offline:
            return blocked("denied")
        if (
            not same_action(original, action)
            or self.snapshot != initial
            or original.expected_revision != initial.revision
        ):
            return blocked("target_changed")
        now = self.now()
        if now >= min(initial.valid_until, choice.send_before, gate.send_before):
            return blocked("expired")
        if gate.send_before > choice.send_before or not initial.accepts(choice, now):
            return blocked("unsupported")
        if not gate.allows(now):
            return blocked("stopped")
        self.update_calls += 1
        self.snapshot = initial.model_copy(
            update={"current": choice.option_id, "revision": uuid4().hex}
        )
        self._sent[original.operation_id] = original, self.snapshot
        return ChangeDispatch(
            dispatch="sent",
            result=ToolResult(
                operation_id=original.operation_id,
                outcome=ToolOutcome.UNKNOWN if self.lose_response else ToolOutcome.SUCCEEDED,
            ),
        )

    async def verify(self, action: Action) -> Verification:
        sent = self._sent.get(action.operation_id)
        if sent is None:
            raise ResourceReadError("not_found")
        original, applied = sent
        if not same_action(original, action):
            raise ActionConflict("전송한 설정 변경과 일치하지 않습니다.")
        choice = SettingChoice.model_validate(original.arguments)
        self._check_access(original.scope, choice.target_ref)
        self.verify_calls += 1
        now = self.now()
        current = self.snapshot
        verdict = Verdict.UNKNOWN
        evidence = {}
        if not self.offline and now < current.valid_until:
            evidence = {"revision": current.revision, "current": current.current}
            # 이후 다른 수정으로 값만 같아졌다면 이 작업의 성공 근거가 되지 않는다.
            if current == applied:
                verdict = Verdict.APPLIED
            elif (
                current.current != choice.option_id
                and current.revision == original.expected_revision
            ):
                verdict = Verdict.NOT_APPLIED
        return Verification(
            operation_id=original.operation_id, verdict=verdict, checked_at=now, evidence=evidence
        )
