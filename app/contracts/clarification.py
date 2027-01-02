"""업무를 구체화하는 질문과 답변. 실행 승인이나 도구 인자를 받지 않는다."""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from ._base import Contract, NonBlank
from .preview import PreviewField


class ClarificationOption(Contract, frozen=True):
    id: NonBlank = Field(max_length=64)
    label: NonBlank = Field(max_length=160)
    description: NonBlank | None = Field(default=None, max_length=400)


class ClarificationPreview(Contract, frozen=True):
    title: NonBlank = Field(max_length=300)
    kind: Literal["single_choice", "text"]
    fields: tuple[PreviewField, ...] = Field(default=(), max_length=8)
    options: tuple[ClarificationOption, ...] = Field(default=(), max_length=8)
    placeholder: NonBlank | None = Field(default=None, max_length=120)
    notice: NonBlank | None = Field(default=None, max_length=500)
    submit_label: NonBlank = Field(default="답변", max_length=24)

    @model_validator(mode="after")
    def check_options(self) -> Self:
        if self.kind == "text":
            if self.options:
                raise ValueError("직접 입력에는 선택지를 지정할 수 없습니다.")
        elif len(self.options) < 2 or self.placeholder is not None:
            raise ValueError("선택형에는 두 개 이상의 선택지만 지정하세요.")
        if len({o.id for o in self.options}) != len(self.options) or len(
            {o.label.strip() for o in self.options}
        ) != len(self.options):
            raise ValueError("선택지의 ID와 이름은 각각 고유해야 합니다.")
        return self


class ClarificationAnswer(Contract, frozen=True):
    """현재 질문의 question_id와 함께 선택형은 option_id, 직접 입력형은 text만 보냅니다."""

    # check_one과 동일하게 null은 답변으로 세지 않는다.
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {"required": [key], "properties": {key: {"type": "string"}}}
                for key in ("option_id", "text")
            ]
        }
    )
    question_id: UUID
    option_id: NonBlank | None = Field(default=None, max_length=64)
    text: NonBlank | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_one(self) -> Self:
        if (self.option_id is None) == (self.text is None):
            raise ValueError("선택지 또는 직접 입력 중 하나만 보내세요.")
        return self


class Clarification(Contract, frozen=True):
    question_id: UUID
    status: Literal["pending", "answered", "cancelled", "expired"] = "pending"
    expires_at: AwareDatetime
    preview: ClarificationPreview

    def resolve(self, answer: ClarificationAnswer) -> str:
        """답변을 체크포인트의 질문과 대조해 사용자가 실제로 본 선택지로 변환한다."""
        if self.question_id != answer.question_id or self.status != "pending":
            raise ValueError("답변을 기다리는 질문이 아닙니다.")
        if self.preview.kind == "text" and answer.text is not None:
            return answer.text.strip()
        for option in self.preview.options:
            if option.id == answer.option_id:
                return option.label
        raise ValueError("질문에 맞는 답변을 보내세요.")
