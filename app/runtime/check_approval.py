"""승인 대기의 최소 저장 자료. 실제 발신 인자와 권한은 만들지 않는다."""

import hashlib
import re
from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, model_validator

from app.contracts import Action, Approval, BookingApprovalView, Scope, TimeWindow
from app.contracts._base import Contract, NonBlank
from app.contracts.booking import AccountChoice, TargetCandidate, TargetRefs
from app.contracts.notification import Option

from .check_selection import CheckSelection, basis_digest
from .checks import ApprovalCandidate, booking_objective

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _destination(label: str) -> str:
    # 기관명과 지점은 구별할 수 있게 남기고 전화번호는 저장하기 전에 가린다.
    text = re.sub(r"(?:\+?\d[\s().-]*){6,}\d", "***", label)
    if not text.isprintable() or not any(c.isalpha() for c in text):
        raise ValueError("통화 대상을 안전하게 표시할 수 없습니다.")
    return text


def target_digest(account: AccountChoice, target: TargetCandidate) -> str:
    # 최초 조회와 재조회는 relation 값이 다르다. 유효 기간은 별도로 비교한다.
    encoded = target.model_dump_json(
        exclude={"relation": True, "calendar_support": {"recheck": {"available_until"}}}
    )
    raw = account.model_dump_json() + "\n" + encoded
    return hashlib.sha256(raw.encode()).hexdigest()


def _objective(alternative, options, **terms):
    text = booking_objective(options, **terms)
    return text.replace("한 번 전화해", "다시 전화해", 1) if alternative else text


class SavedCandidate(Contract, frozen=True):
    """원본과 값 참조를 복사하지 않고 같은 대상·조건을 다시 확인할 수 있는 정보."""

    candidate_version: Literal[1] = 1
    operation_id: UUID
    task_id: UUID
    owner: Scope
    proposal_id: UUID
    basis_digest: Digest
    account_id: UUID
    target_refs: TargetRefs
    event_revision: NonBlank | None
    target_digest: Digest
    view: BookingApprovalView
    previous_approval_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)

    alternative: Literal[True] | None = Field(default=None, exclude_if=lambda v: v is None)

    @property
    def phone_tool(self) -> str:
        return "propose_alternative" if self.alternative else "propose_booking"

    @model_validator(mode="after")
    def check_terms(self) -> Self:
        view = self.view
        refs = self.target_refs
        reschedule = refs.target_ref is not None
        confirms = "confirm_within_limits" in view.allowed_options
        calendar = view.calendar_before is not None
        if (
            (view.reason == "initial") != (self.previous_approval_id is None)
            or (view.reason == "alternative" and not self.alternative)
            or (
                self.alternative
                and (
                    view.reason not in ("alternative", "reconfirm")
                    or not reschedule
                    or not confirms
                    or len(view.approval.allowed_windows) != 1
                )
            )
            or (view.reason == "alternative" and len(view.allowed_options) != 1)
            or self.previous_approval_id == view.approval.approval_id
            or (confirms and view.allowed_options[-1] != "confirm_within_limits")
            or (reschedule and (not refs.event_id or refs.account_id != self.account_id))
            or (not reschedule and (refs.event_id or refs.booking_ref))
            or reschedule != (self.event_revision is not None)
            or (reschedule and confirms and not view.duration_minutes)
            or (not confirms and view.duration_minutes is not None)
            or (calendar and not reschedule)
            or view.approval.calendar_effect != ("update" if calendar else "none")
            or _destination(view.approval.destination) != view.approval.destination
            or view.approval.objective
            != _objective(
                self.alternative,
                view.allowed_options,
                reschedule=reschedule,
                duration=view.duration_minutes,
                calendar=calendar,
            )
        ):
            raise ValueError("예약 승인 범위와 표시가 일치하지 않습니다.")
        return self

    @classmethod
    def build(
        cls,
        candidate: ApprovalCandidate,
        approval: Approval,
        view_version: int,
        *,
        previous_approval_id: UUID | None = None,
    ) -> Self:
        action = approval.action
        if (
            action.arguments != {"candidate_id": str(action.operation_id)}
            or action.expected_revision is not None
            or approval.preview is not None
            or approval.recovery_reason is not None
            or approval.expires_at > candidate.expires_at
        ):
            raise ValueError("승인 참조 또는 마감이 올바르지 않습니다.")
        return cls._snapshot(
            candidate,
            action.operation_id,
            candidate.render(approval, view_version),
            previous_approval_id,
        )

    @classmethod
    def _snapshot(
        cls,
        candidate: ApprovalCandidate,
        operation_id: UUID,
        view: BookingApprovalView,
        previous_approval_id: UUID | None,
    ) -> Self:
        context, target = candidate.context, candidate.target
        public = view.approval.model_copy(update={"destination": _destination(target.destination)})
        return cls(
            operation_id=operation_id,
            task_id=context.task_id,
            owner=context.owner,
            proposal_id=context.basis.proposal.proposal_id,
            basis_digest=basis_digest(context.basis, context.limits),
            account_id=context.account.account_id,
            target_refs=target.refs,
            event_revision=target.event.revision if target.event else None,
            target_digest=target_digest(context.account, target),
            view=view.model_copy(
                update={
                    "approval": public,
                    "reason": "changed" if previous_approval_id else "initial",
                }
            ),
            previous_approval_id=previous_approval_id,
        )

    def validate_for(
        self, approval: Approval, selection: CheckSelection, view_version: int
    ) -> None:
        from .check_state import identify_target

        self.check_terms()
        action, display = approval.action, self.view.approval
        identity = selection.binding
        target = selection.target
        key = identify_target(self.owner, self.target_refs) if self.target_refs.target_ref else None
        if (
            not identity
            or identity.digest != self.basis_digest
            or identity.owner != self.owner
            or identity.task_id != self.task_id
            or identity.run_id != display.run_id
            or (identity.purpose == "reschedule") != bool(key)
            or not selection.account
            or selection.account.account_id != self.account_id
            or selection.candidate_id != self.operation_id
            or selection.target_key != key
            or selection.question_id
            or selection.choices
            or selection.option_ids
            or (
                target
                and (target.refs != self.target_refs or target.revision != self.event_revision)
            )
            or action.task_id != self.task_id
            or action.scope != self.owner
            or action.tool_name != self.phone_tool
            or action.operation_id != self.operation_id
            or action.arguments != {"candidate_id": str(self.operation_id)}
            or action.expected_revision is not None
            or approval.preview is not None
            or approval.status != "pending"
            or approval.recovery_reason is not None
            or approval.approval_id != display.approval_id
            or approval.expires_at != display.expires_at
            or self.view.view_version != view_version
        ):
            raise ValueError("저장된 승인과 선택 근거가 일치하지 않습니다.")

    def matches(self, candidate: ApprovalCandidate, *, inquiry_only: bool = False) -> bool:
        """새로 확인한 원본과 지원 조건이 기존 마감까지 같은 약속을 지킬 수 있어야 한다."""
        if candidate.operation_id not in (None, self.operation_id):
            return False
        display = self.view.approval
        if inquiry_only:
            # 이미 선택한 문의를 실행할 때는 확정용 정보·권한을 다시 요청하지 않는다.
            return (
                len(candidate.calls) == 1
                and candidate.calls[0].requirements.mode == "inquire_only"
                and candidate.calls[0].matches_view(self.view)
                and self.target_digest == target_digest(candidate.context.account, candidate.target)
                and self.owner == candidate.context.owner
                and self.task_id == candidate.context.task_id
                and self.proposal_id == candidate.context.basis.proposal.proposal_id
                and self.basis_digest
                == basis_digest(candidate.context.basis, candidate.context.limits)
                and candidate.expires_at >= display.expires_at
            )
        try:
            # 더 길어진 기한으로는 연장하지 않고, 더 짧아지면 원래 표시와 달라져 탈락한다.
            if self.view.reason in ("alternative", "reconfirm"):
                # 최초 조회 한도와 다른 구간은 직전 통화의 대안 근거까지 별도로 검증한다.
                candidate = candidate.model_copy(
                    update={
                        "calls": tuple(
                            c
                            for c in candidate.calls
                            if c.requirements.mode in self.view.allowed_options
                        )
                    }
                )
                if not candidate.calls:
                    return False
            view = candidate.view_for(
                display.approval_id, display.expires_at, self.view.view_version
            )
            if self.view.reason in ("alternative", "reconfirm"):
                return (
                    self.target_digest == target_digest(candidate.context.account, candidate.target)
                    and self.target_refs == candidate.target.refs
                    and self.owner == candidate.context.owner
                    and self.task_id == candidate.context.task_id
                    and self.proposal_id == candidate.context.basis.proposal.proposal_id
                    and self.view
                    == view.model_copy(
                        update={
                            "reason": self.view.reason,
                            "approval": view.approval.model_copy(
                                update={
                                    "destination": _destination(view.approval.destination),
                                    "objective": self.view.approval.objective,
                                }
                            ),
                        }
                    )
                )
            return (
                self._snapshot(candidate, self.operation_id, view, self.previous_approval_id)
                == self
            )
        except ValueError:
            return False

    def followup(
        self,
        option: Option,
        view_version: int,
        *,
        window: TimeWindow | None = None,
        approval_id: UUID | None = None,
        operation_id: UUID | None = None,
    ) -> tuple[Approval, Self]:
        # 재확인은 동일 P에서 사용자가 고른 한 가지, 대안은 새로운 P의 정확한 한 구간이다.
        old = self.view
        confirm = option == "confirm_within_limits"
        if option not in old.allowed_options or (window and not confirm):
            raise ValueError
        alternative = True if window else self.alternative
        op = (operation_id or uuid4()) if window else self.operation_id
        if window and op == self.operation_id:
            raise ValueError
        calendar = old.calendar_before if confirm else None
        duration = old.duration_minutes if confirm else None
        public = old.approval.model_copy(
            update={
                "approval_id": approval_id or uuid4(),
                "allowed_windows": (window,) if window else old.approval.allowed_windows,
                "calendar_effect": "update" if calendar else "none",
                "disclosure_fields": old.approval.disclosure_fields if confirm else (),
                "objective": _objective(
                    alternative,
                    (option,),
                    reschedule=bool(self.target_refs.target_ref),
                    duration=duration,
                    calendar=bool(calendar),
                ),
            }
        )
        view = BookingApprovalView(
            approval=public,
            allowed_options=(option,),
            view_version=view_version,
            reason="alternative" if window else "reconfirm",
            dial_before=old.dial_before,
            confirm_before=old.confirm_before if confirm else None,
            calendar_before=calendar,
            duration_minutes=duration,
        )
        saved = self.model_copy(
            update={
                "operation_id": op,
                "view": view,
                "previous_approval_id": old.approval.approval_id,
                "alternative": alternative,
            }
        )
        saved.check_terms()
        return Approval(
            approval_id=public.approval_id,
            expires_at=public.expires_at,
            action=Action(
                operation_id=op,
                task_id=self.task_id,
                scope=self.owner,
                tool_name=saved.phone_tool,
                arguments={"candidate_id": str(op)},
            ),
        ), saved
