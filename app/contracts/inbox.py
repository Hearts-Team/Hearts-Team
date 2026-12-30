"""제안과 진행 상황의 표시 정보. 실행할 원본과 소유자는 서버가 다시 조회한다."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, StrictBool

from ._base import Contract, NonBlank
from .agenda import InquiryNeeded

ActionName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,71}$")]
BookingStage = Literal["checking", "calling", "in_call", "reporting"]


class InboxConfig(Contract):
    lab: bool
    live_model: bool


class Button(Contract):
    action: ActionName
    label: NonBlank
    style: Literal["primary", "secondary", "danger", "photo"] = "secondary"


class ContactRequest(InquiryNeeded):
    proposal_id: UUID


class CheckupCall(Contract):
    run_id: UUID
    destination: NonBlank


class Card(Contract):
    id: UUID
    kind: Literal["booking", "delivery", "return", "call", "refund", "lab"]
    title: NonBlank
    message: NonBlank
    details: list[NonBlank] = Field(default_factory=list)
    actions: list[Button] = Field(default_factory=list)
    # Push reference for deep linking only. Commands always target the versioned card ID.
    reference_id: UUID | None = Field(default=None, exclude_if=lambda v: v is None)
    booking_stage: BookingStage | None = Field(default=None, exclude_if=lambda v: v is None)
    checkup_call: CheckupCall | None = Field(default=None, exclude_if=lambda v: v is None)
    inquiry_needed: ContactRequest | None = Field(default=None, exclude_if=lambda v: v is None)


class Page(Contract):
    cards: list[Card]
    refresh_after: int | None = Field(default=None, ge=2, le=300)


class Command(Contract):
    request_id: UUID
    target_id: UUID
    action: ActionName


class Photo(Contract):
    request_id: UUID
    target_id: UUID
    image: str = Field(min_length=4, max_length=57_344, repr=False)
    consent: StrictBool
