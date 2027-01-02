"""연결 계정에서 이미 확인한 한 설정을 허용된 값 중 하나로 바꾸는 도구 입력."""

from datetime import datetime
from typing import Self

from pydantic import AwareDatetime, Field, model_validator

from ._base import Contract, NonBlank
from .task import Scope


class SettingOption(Contract, frozen=True):
    key: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}$")
    label: NonBlank = Field(max_length=100)


class SettingChoice(Contract, frozen=True):
    """모델은 option_id만 제안한다. 대상과 전송 기한은 서버가 고정한다."""

    target_ref: NonBlank = Field(max_length=200)
    option_id: NonBlank = Field(max_length=80)
    send_before: AwareDatetime


class SettingSnapshot(Contract, frozen=True):
    """버전은 현재 값, 대상과 선택지의 의미를 모두 포함해야 한다."""

    scope: Scope
    target_ref: NonBlank = Field(max_length=200)
    revision: NonBlank
    account_label: NonBlank = Field(max_length=100)
    subject: NonBlank = Field(max_length=200)
    field_label: NonBlank = Field(max_length=80)
    current: NonBlank
    options: tuple[SettingOption, ...] = Field(min_length=2)
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def check_options(self) -> Self:
        if self.scope.account_id is None:
            raise ValueError("변경할 계정이 필요합니다.")
        keys = {item.key for item in self.options}
        labels = {item.label.strip() for item in self.options}
        if len(keys) != len(self.options) or len(labels) != len(self.options):
            raise ValueError("선택지 키와 표시 문구가 각각 고유해야 합니다.")
        if self.current not in keys:
            raise ValueError("원래 설정값을 확인할 수 없습니다.")
        return self

    def accepts(self, choice: SettingChoice, now: datetime) -> bool:
        return (
            now.utcoffset() is not None
            and now < choice.send_before <= self.valid_until
            and choice.target_ref == self.target_ref
            and choice.option_id != self.current
            and any(option.key == choice.option_id for option in self.options)
        )
