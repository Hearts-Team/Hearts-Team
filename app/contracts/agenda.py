"""본인이 직접 저장한 일정과 마감. 문의 권한은 개별 승인에서만 생긴다."""

from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from ._base import Contract, NonBlank
from .notification import TimeWindow


def valid_date(value: datetime) -> bool:
    return 1 < value.year < 9999


class Inquiry(Contract, frozen=True):
    destination: NonBlank = Field(max_length=64)
    phone_number: NonBlank = Field(max_length=32, repr=False)
    windows: tuple[TimeWindow, ...] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def validate_windows(self) -> Self:
        if any(a.end > b.start for a, b in zip(self.windows, self.windows[1:])):
            raise ValueError("문의 구간은 시간순으로 겹치지 않게 지정하세요.")
        if not all(valid_date(t) for w in self.windows for t in (w.start, w.end)):
            raise ValueError("문의 구간의 연도를 확인하세요.")
        if not self.destination.isprintable():
            raise ValueError("수신처 이름에 제어 문자를 넣을 수 없습니다.")
        return self


class InquiryNeeded(Contract, frozen=True):
    """문의처를 물을 화면에 채워 둘 내용."""

    subject: str
    starts_at: AwareDatetime | None
    deadline: AwareDatetime | None
    preferred_window: TimeWindow | None = Field(default=None, exclude_if=lambda v: v is None)
    ends_at: bool = Field(description="예약이 끝나는 시각도 받아야 하는지")


class ProposalInquiry(Contract, frozen=True):
    """문의처를 모르는 제안에 사용자가 더하는 것. 알림에 적힌 번호도 사용자가 확인한 뒤에만 쓴다."""

    inquiry: Inquiry = Field(repr=False)
    ends_at: AwareDatetime | None = Field(
        default=None, description="예약이 끝나는 시각. inquiry_needed.ends_at이 true일 때 필요하다."
    )


class AgendaDraft(Contract, frozen=True):
    title: NonBlank = Field(max_length=100)
    window: TimeWindow | None = None
    deadline: AwareDatetime | None = None
    inquiry: Inquiry | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_time(self) -> Self:
        if (self.window is None) == (self.deadline is None):
            raise ValueError("일정 구간 또는 마감 시각 하나가 필요합니다.")
        if (
            self.deadline
            and not valid_date(self.deadline)
            or self.window
            and not all(valid_date(t) for t in (self.window.start, self.window.end))
        ):
            raise ValueError("일정의 연도를 확인하세요.")
        if not self.title.isprintable():
            raise ValueError("제목에 제어 문자를 넣을 수 없습니다.")
        if self.deadline and self.inquiry and self.inquiry.windows[-1].end > self.deadline:
            raise ValueError("마감 뒤에는 문의 시간을 지정할 수 없습니다.")
        return self


class AgendaWrite(AgendaDraft):
    expected_revision: UUID | None = None


class AgendaEntry(AgendaDraft):
    event_id: UUID
    revision: UUID
