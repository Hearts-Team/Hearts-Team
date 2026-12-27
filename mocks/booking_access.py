"""승인 원본과 가상 정보 보관소를 전화 대역의 응답 자료와 분리한다."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.contracts import Action, BookingApprovalView, BookingDecision, Scope
from app.contracts.booking import (
    ApprovedCall,
    CallEvidence,
    DisclosurePermission,
    TargetCandidate,
    TargetQuery,
)
from app.contracts.interfaces import BookingResources
from app.contracts.operations import same_action


@dataclass(frozen=True)
class _Binding:
    action: Action
    run_id: UUID
    resource_id: str
    target: TargetCandidate


class FakeCallAccess:
    """Runtime이 이미 저장한 선택과 최초 P를 주입한다. 실제 이름·번호는 저장하지 않는다."""

    def __init__(
        self,
        owner: Scope,
        resources: BookingResources,
        *,
        now: Callable[[], datetime],
        permissions: tuple[DisclosurePermission, ...] = (),
    ):
        self.owner = owner
        self.resources = resources
        self.now = now
        self.permissions = {p.disclosure: p for p in permissions}
        if len(self.permissions) != len(permissions):
            raise ValueError("같은 정보 참조에 대한 사용 근거가 중복됐습니다.")
        self._bound: dict[UUID, _Binding] = {}
        self._used: set[UUID] = set()
        self._latest: dict[UUID, UUID] = {}

    def permits(self, call: ApprovedCall) -> bool:
        """필요한 항목만 검사한다. 문의에는 조회할 본인 정보가 없다."""
        proofs = tuple(self.permissions[d] for d in call.disclosures if d in self.permissions)
        return call.permits_disclosure(self.owner, proofs, self.now())

    def bind(
        self,
        action: Action,
        view: BookingApprovalView,
        decision: BookingDecision,
        *,
        resource_id: str,
        target: TargetCandidate,
        decided_at: datetime | None = None,
        previous_report: CallEvidence | None = None,
    ) -> bool:
        call = ApprovedCall.model_validate(action.arguments)
        now = self.now()
        # 즉시 선택하는 대역은 현재 시각, Runtime은 저장 거래에서 확정한 결정 시각을 쓴다.
        if decided_at is None:
            decided_at = now
        if (
            action.scope != self.owner
            or action.operation_id in self._bound
            or decision.approval_id in self._used
            or not decided_at <= now < call.requirements.dial_before
            or not call.matches_choice(view, decision, decided_at=decided_at)
            or view.approval.destination != target.destination
            or not target.matches_call(call.requirements)
            or not self.permits(call)
        ):
            return False
        latest = self._latest.get(view.approval.run_id)
        # 대안 승인 뒤 P2 진입 전에 중단되면 재확인 화면에도 P1의 미변경 보고가 필요하다.
        reconfirm_alternative = view.reason == "reconfirm" and latest is not None
        if view.reason == "alternative" or reconfirm_alternative:
            if previous_report is None or previous_report.operation_id is None:
                return False
            prior = self._bound.get(previous_report.operation_id)
            if (
                not prior
                or prior.run_id != view.approval.run_id
                or prior.action.task_id != action.task_id
                or prior.action.operation_id != latest
                or not previous_report.supports_alternative(prior.action, call.requirements)
            ):
                return False
            if reconfirm_alternative:
                previous = ApprovedCall.model_validate(prior.action.arguments)
                windows = call.requirements.windows
                if (
                    len(windows) != 1
                    or prior.resource_id != resource_id
                    or prior.target.refs != target.refs
                    or previous.disclosures != call.disclosures
                    or previous.requirements.model_copy(update={"windows": windows})
                    != call.requirements
                ):
                    return False
        elif latest is not None or previous_report is not None:
            return False
        self._latest[view.approval.run_id] = action.operation_id
        self._bound[action.operation_id] = _Binding(
            action.model_copy(deep=True), view.approval.run_id, resource_id, target
        )
        self._used.add(decision.approval_id)
        return True

    async def __call__(self, action: Action) -> bool:
        """전용 발신부가 실제로 넘기기 직전에 원래 대상·수신처·허용을 다시 확인한다."""
        binding = self._bound.get(action.operation_id)
        if (
            not binding
            or not same_action(binding.action, action)
            or self._latest[binding.run_id] != action.operation_id
        ):
            return False
        call = ApprovedCall.model_validate(binding.action.arguments)
        req = call.requirements
        target = binding.target
        refs = target.refs
        if self.owner.account_id is not None and refs.account_id != self.owner.account_id:
            return False
        selected = self.owner.model_copy(update={"account_id": refs.account_id})
        current = await self.resources.inspect_target(
            selected,
            TargetQuery(
                resource_id=binding.resource_id,
                candidate_event_id=refs.event_id,
                previous=refs if target.relation == "same" else None,
            ),
        )
        if current.status != "unique" or current.candidates[0] != target:
            return False
        contact = await self.resources.resolve_contact(
            self.owner, req.branch_ref, req.contact_ref, binding.action.operation_id
        )
        return (
            self._latest[binding.run_id] == action.operation_id
            and (contact.branch_ref, contact.contact_ref) == (req.branch_ref, req.contact_ref)
            and current.checked_at <= self.now() < current.valid_until
            and self.permits(call)
        )
