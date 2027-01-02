"""알림에서 시작하는 예약 제안과 승인·결과 규격."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from ._base import Contract, NonBlank

Option = Literal["inquire_only", "confirm_within_limits"]
DisclosureField = Literal["name", "birth_date"]
# 앱이 등록과 해제를 합쳐 매기는 번호. 새 요청마다 1씩 늘린다. 휴대폰 시각은 되돌아갈 수 있어 쓰지 않는다.
DeviceSequence = Annotated[int, Field(ge=1, le=2**53 - 1)]


class DeviceRegistration(Contract):
    platform: Literal["ios", "android"]
    push_token: NonBlank | None = Field(default=None, max_length=4096, repr=False)
    sequence: DeviceSequence | None = None


class IncomingNotification(Contract):
    """선택한 앱에서 수집을 허용한 부분만 받는다. 소유자는 인증 정보에서 정한다."""

    device_id: UUID
    request_id: UUID
    source: NonBlank = Field(max_length=200)
    occurred_at: AwareDatetime
    excerpt: NonBlank = Field(max_length=1000, repr=False)
    calendar_event_id: UUID | None = None
    calendar_revision: UUID | None = None

    @model_validator(mode="after")
    def check_revision(self) -> Self:
        if self.calendar_revision is not None and self.calendar_event_id is None:
            raise ValueError("원본 버전에는 일정 ID가 필요합니다.")
        return self


class _Snapshot(Contract):
    model_config = ConfigDict(frozen=True)


class NotificationFacts(_Snapshot):
    """Event.payload에 넣는 최소 정보. 발췌와 전화번호는 포함하지 않는다."""

    subject: NonBlank = Field(max_length=100)
    starts_at: AwareDatetime | None = None
    deadline: AwareDatetime | None = None


class Proposal(_Snapshot):
    proposal_id: UUID
    kind: Literal["schedule_conflict", "deadline_approaching"]
    message: NonBlank = Field(max_length=300)
    expires_at: AwareDatetime


class PushNotification(_Snapshot):
    """플랫폼별 전송 전의 공통 참조. 표시 내용은 인증 후 조회한다."""

    kind: Literal["proposal", "approval", "result", "mail"]
    reference_id: UUID = Field(
        description="종류에 따라 proposal_id, approval_id, run_id, 메일 알림의 notice_id"
    )
    expires_at: AwareDatetime


class ProposalCheck(Contract):
    request_id: UUID


class PreferenceAnswer(Contract):
    question_id: UUID
    option_id: NonBlank = Field(max_length=64)
    answered_at: AwareDatetime


class TimeWindow(_Snapshot):
    """시작은 포함하고 끝은 포함하지 않는다."""

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.end <= self.start:
            raise ValueError("끝은 시작보다 뒤여야 합니다.")
        return self


class CalendarEvent(_Snapshot):
    event_id: NonBlank
    revision: NonBlank
    title: NonBlank
    window: TimeWindow


class CalendarSnapshot(_Snapshot):
    account_id: UUID
    synced_at: AwareDatetime
    period: TimeWindow
    events: tuple[CalendarEvent, ...]


class BookingApproval(_Snapshot):
    """서버가 제시한 두 선택지의 표시 정보. 확정 조건과 일정 반영은 문의에 적용하지 않는다."""

    run_id: UUID
    approval_id: UUID
    expires_at: AwareDatetime
    destination: NonBlank = Field(max_length=100)
    objective: NonBlank = Field(max_length=300)
    allowed_windows: tuple[TimeWindow, ...] = Field(min_length=1)
    disclosure_fields: tuple[DisclosureField, ...] = ()
    calendar_effect: Literal["none", "create", "update"]


class BookingDecision(_Snapshot):
    """예약용 결정만 표현한다. 조건 수정이나 다른 작업의 승인은 허용하지 않는다."""

    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {"approve": {"const": True}, "option_id": {"type": "string"}},
                    "required": ["option_id"],
                },
                {"properties": {"approve": {"const": False}, "option_id": {"type": "null"}}},
            ],
        }
    )
    approval_id: UUID
    approve: bool = Field(strict=True)
    option_id: Option | None = None

    @model_validator(mode="after")
    def check_option(self) -> Self:
        if self.approve != (self.option_id is not None):
            raise ValueError("승인할 때만 선택지 하나를 보내세요.")
        return self


class BookingResult(_Snapshot):
    """통화 보고를 해석한 업무 결과. 통화 종료 상태나 캘린더 반영 여부와 구분한다."""

    outcome: Literal["CONFIRMED", "ANSWERED", "ALTERNATIVE", "DECLINED", "NEEDS_USER", "UNKNOWN"]
    confirmed_start: AwareDatetime | None = None
    confirmed_end: AwareDatetime | None = None
    alternatives: tuple[AwareDatetime, ...] = ()
    calendar: Literal["not_requested", "created", "updated", "failed", "unknown"] = "not_requested"
    summary: NonBlank = Field(max_length=2000)

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if self.outcome == "CONFIRMED":
            if self.confirmed_start is None:
                raise ValueError("예약 확정에는 시작 시각이 필요합니다.")
            if self.confirmed_end is not None and self.confirmed_end <= self.confirmed_start:
                raise ValueError("예약 종료 시각이 시작 시각보다 늦어야 합니다.")
        elif self.confirmed_start is not None or self.confirmed_end is not None:
            raise ValueError("확정되지 않은 시간은 대안으로만 전달하세요.")
        elif self.calendar != "not_requested":
            raise ValueError("예약이 확정되어야 일정을 반영할 수 있습니다.")
        if self.outcome == "ALTERNATIVE" and not self.alternatives:
            raise ValueError("대안 시각이 필요합니다.")
        return self
