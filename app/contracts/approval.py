"""승인 대상과 유효 범위 및 사용자 결정."""

from enum import StrEnum
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from ._base import Contract, NonBlank
from .action import Action
from .preview import PreviewField


class ApprovalField(PreviewField):
    """읽기 전용 표시 행. 변경이면 before와 새 값인 value를 함께 보여준다."""

    before: NonBlank | None = Field(default=None, max_length=4000)


class ApprovalInput(Contract, frozen=True):
    """편집할 문자열 인자. 초안과 확정값 모두 Action.arguments[key]에서 읽는다."""

    key: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]*$", max_length=80)
    label: NonBlank = Field(max_length=80)
    max_length: int = Field(ge=1, le=4000)
    required: bool = False


class ApprovalPreview(Contract, frozen=True):
    """서버가 만든 승인 카드. 표시용 텍스트를 실행 인자에 합치지 않는다."""

    title: NonBlank = Field(max_length=100)
    fields: tuple[ApprovalField, ...] = Field(min_length=1, max_length=32)
    inputs: tuple[ApprovalInput, ...] = Field(default=(), max_length=16)
    notice: NonBlank | None = Field(default=None, max_length=1000)
    approve_label: NonBlank = Field(default="승인하고 실행", max_length=40)
    reject_label: NonBlank = Field(default="거절", max_length=40)

    @model_validator(mode="after")
    def unique_inputs(self) -> Self:
        if len({item.key for item in self.inputs}) != len(self.inputs):
            raise ValueError("수정 항목의 키가 중복됩니다.")
        return self

    def check_inputs(self, action: Action) -> None:
        for item in self.inputs:
            value = action.arguments.get(item.key)
            if not isinstance(value, str) or len(value) > item.max_length:
                raise ValueError("수정할 인자의 형식이나 길이가 올바르지 않습니다.")
            if item.required and not value.strip():
                raise ValueError("필수 항목이 비어 있습니다.")


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class Approval(Contract, frozen=True):
    approval_id: UUID
    action: Action
    preview: ApprovalPreview | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING
    expires_at: AwareDatetime
    # 재확인에서는 새 승인 ID로 저장된 작업의 실행 여부만 결정한다.
    recovery_reason: Literal["unconfirmed_decision", "unknown_outcome"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @field_validator("action")
    @classmethod
    def snapshot_action(cls, action: Action) -> Action:
        # 원본의 중첩 인자가 나중에 수정돼도 승인 당시 값은 유지한다.
        return action.model_copy(deep=True)
