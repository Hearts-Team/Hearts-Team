"""예약처와 사전에 합의한 단일 확정 API. 전화 서비스와 분리하며 설정이 없으면 동작하지 않는다."""

import hashlib
import hmac
import os
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, Field, SecretStr, model_validator

from app.contracts import Action, Scope, TimeWindow, ToolOutcome, Verdict
from app.contracts._base import Contract
from app.contracts.operations import ResourceReadError
from app.integration.connectors.google_calendar import GoogleCalendar
from app.integration.connectors.kat import normalize

from .booking_phone import allowed_destination


class GoogleBinding(Contract, frozen=True):
    account_id: UUID
    event_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,256}$")
    etag: str = Field(min_length=1, max_length=256)
    token: SecretStr = Field(min_length=1)


class Binding(Contract, frozen=True):
    owner: Scope
    source_id: UUID
    source_revision: UUID
    destination: str = Field(min_length=1, max_length=64)
    number: SecretStr
    original_reservation: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$", repr=False
    )
    clinic: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    origin: str = Field(pattern=r"^https://[A-Za-z0-9.-]+$")
    token: SecretStr = Field(min_length=16)
    name: SecretStr = Field(min_length=1, max_length=64)
    birthday: date | None = Field(default=None, repr=False)
    google: GoogleBinding | None = None
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def validate_scope(self):
        moving = self.original_reservation is not None
        if moving != (self.google is not None) or moving == (self.birthday is not None):
            raise ValueError("기존 예약에는 Google 원본만, 신규 검진에는 생년월일만 연결하세요.")
        normalize(self.number.get_secret_value())
        return self


class Confirmation(Contract, frozen=True):
    operation_id: UUID
    receipt_id: UUID
    clinic: str
    window: TimeWindow
    status: Literal["confirmed", "declined"]
    recorded_at: AwareDatetime
    terms: str


class Partner:
    """한 계정과 한 원본만 다루는 시범 연결. 기기 입력으로 발송 주소나 신원을 고를 수 없다."""

    def __init__(self, binding: Binding, http: httpx.AsyncClient):
        self.binding = binding
        self.http = http
        self.google = None
        if ref := binding.google:
            self.google = GoogleCalendar({ref.account_id: ref.token.get_secret_value}, http=http)
        # 바뀐 대상, 신원, 전달 항목이나 원본으로 기존 카드를 재사용하지 않는다.
        self.terms = hmac.new(
            binding.token.get_secret_value().encode(),
            b"\0".join(
                x.encode()
                for x in (
                    binding.model_dump_json(),
                    normalize(binding.number.get_secret_value()),
                    binding.name.get_secret_value(),
                )
            ),
            hashlib.sha256,
        ).hexdigest()

    @classmethod
    def configured(cls) -> Binding | None:
        path = os.environ.get("HEARTS_BOOKING_PARTNER_FILE")
        if not path:
            return None
        try:
            file = Path(path)
            if not file.is_absolute() or not file.is_file() or file.stat().st_mode & 0o077:
                raise ValueError
            binding = Binding.model_validate_json(file.read_bytes())
            if "HEARTS_BOOKING_INQUIRY_NUMBERS" not in os.environ or not allowed_destination(
                binding.number.get_secret_value()
            ):
                raise ValueError
            return binding
        except (ValueError, OSError):
            raise ValueError("예약처 연결 파일의 권한, 대상과 형식을 확인하세요.") from None

    def matches(
        self, owner: Scope, event: UUID, revision: UUID, destination: str, move: bool
    ) -> bool:
        b = self.binding
        return (
            b.owner == owner
            and b.source_id == event
            and b.source_revision == revision
            and f"{b.destination} · 끝 {normalize(b.number.get_secret_value())[-4:]}" == destination
            and move == (b.google is not None)
            and move == (b.birthday is None)
            and move == bool(b.original_reservation)
        )

    def eligible(self, number: str, at: datetime) -> bool:
        return (
            self.binding.expires_at > at
            and "HEARTS_BOOKING_INQUIRY_NUMBERS" in os.environ
            and allowed_destination(number)
            and normalize(number) == normalize(self.binding.number.get_secret_value())
        )

    async def current(self, original: TimeWindow | None, slot: TimeWindow) -> bool:
        """원본과 후보 시각을 실시간으로 읽는다. 다른 계정이나 충돌이 있는 시간은 제외한다."""
        if not (ref := self.binding.google):
            return original is None
        if not original or not self.google:
            return False
        scope = self.binding.owner.model_copy(update={"account_id": ref.account_id})
        snapshot = await self.google.list_events(scope, original)
        if not any(
            e.event_id == ref.event_id and e.revision == ref.etag and e.window == original
            for e in snapshot.events
        ):
            return False
        if original.start < slot.end and slot.start < original.end:
            return False
        return not (await self.google.list_events(scope, slot)).events

    async def exchange(
        self, operation_id: UUID, window: TimeWindow, *, submit: bool
    ) -> Confirmation | None:
        """예약처가 보장하는 멱등 PUT과 읽기 전용 GET. 확인 불가 시 재발송하지 않는다."""
        b = self.binding
        if submit and (
            not self.eligible(b.number.get_secret_value(), datetime.now(b.expires_at.tzinfo))
            or window.start <= datetime.now(window.start.tzinfo)
        ):
            return None
        url = f"{b.origin}/v1/clinics/{b.clinic}/reservations/{operation_id}"
        headers = {"Authorization": "Bearer " + b.token.get_secret_value()}
        try:
            if submit:
                person = {"name": b.name.get_secret_value()}
                if b.birthday is not None:
                    person["date_of_birth"] = b.birthday.isoformat()
                data = {
                    "mode": "move" if b.google else "new",
                    "person": person,
                    "window": window.model_dump(mode="json"),
                    "terms": self.terms,
                    "expires_at": min(b.expires_at, window.start).isoformat(),
                }
                if b.original_reservation:
                    data["original_reservation"] = b.original_reservation
                response = await self.http.put(
                    url,
                    headers=headers | {"Idempotency-Key": str(operation_id)},
                    json=data,
                    follow_redirects=False,
                )
            else:
                response = await self.http.get(url, headers=headers, follow_redirects=False)
            if response.status_code not in (200, 201):
                return None
            reply = Confirmation.model_validate_json(response.content)
            if (
                reply.operation_id == operation_id
                and reply.clinic == b.clinic
                and reply.window == window
                and reply.terms == self.terms
                and reply.recorded_at < min(b.expires_at, window.start)
            ):
                return reply
        except (httpx.HTTPError, ValueError):
            pass
        return None

    async def applied(self, action: Action, *, submit: bool = False) -> bool:
        ref = self.binding.google
        if (
            not ref
            or not self.google
            or action.scope != self.binding.owner.model_copy(update={"account_id": ref.account_id})
            or action.arguments.get("event_id") != ref.event_id
            or action.expected_revision != ref.etag
        ):
            raise ResourceReadError("incomplete")
        if submit and (await self.google.update(action)).outcome == ToolOutcome.FAILED:
            return False
        verification = await self.google.verify(action)
        return (
            verification.verdict == Verdict.APPLIED
            and verification.evidence.get("event_id") == ref.event_id
        )
