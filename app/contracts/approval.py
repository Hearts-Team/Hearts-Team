"""승인 대상과 유효 범위 및 사용자 결정."""

from enum import StrEnum
from uuid import UUID

from pydantic import AwareDatetime, field_validator

from ._base import Contract
from .action import Action


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class Approval(Contract, frozen=True):
    approval_id: UUID
    action: Action
    status: ApprovalStatus = ApprovalStatus.PENDING
    expires_at: AwareDatetime

    @field_validator("action")
    @classmethod
    def snapshot_action(cls, action: Action) -> Action:
        # 원본의 중첩 인자가 나중에 수정돼도 승인 당시 값은 유지한다.
        return action.model_copy(deep=True)
