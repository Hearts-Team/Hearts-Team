"""알림을 인증한 소유자의 Hearts 일정에 연결하고 승인된 문의만 전화 서비스에 넘긴다."""

import asyncio
import hashlib
import logging
import os
import re
import unicodedata
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid5
from weakref import WeakValueDictionary

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.contracts import (
    CalendarSnapshot,
    DeviceRegistration,
    Event,
    IncomingNotification,
    NotificationFacts,
    Proposal,
    Scope,
)
from app.contracts.agenda import AgendaEntry
from app.contracts.operations import ResourceReadError
from app.core.config import default_mode
from app.core.database import booking_database
from app.integration.agenda import Agenda, account_id
from app.proactivity.booking_store import BookingStore, Periods, Receipt
from app.proactivity.reasoning import Proposals
from app.runtime.check_delivery import DeliveryProviders
from app.runtime.check_execution import ExecutionProviders
from app.runtime.check_registry import ProposalRegistry
from app.runtime.check_requests import CheckInputs, CheckProviders
from app.runtime.checkpoint import RuntimeStore, Storage
from app.runtime.checks import ProposalNotRegistered, overlaps

from .apns import APNs
from .booking_outbox import BookingOutbox
from .booking_phone import KatBookingPhone
from .fcm import FCM
from .inquiry import InquiryResources
from .phone import PhoneService

logger = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Received(BaseModel):
    event_id: UUID
    proposal_ids: list[UUID]


def _text(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


async def _match(agenda: Agenda, body: IncomingNotification) -> list[AgendaEntry]:
    if body.calendar_event_id:
        item = await agenda.get(body.calendar_event_id)
        if body.calendar_revision and body.calendar_revision != item.revision:
            raise HTTPException(409, "일정 버전이 바뀌었습니다. 최신 원본을 확인하세요.")
        return [item]
    # 발췌에서 일정의 시간·번호를 만들어 내지 않는다. 항목 전체 이름이 분명할 때만 연결한다.
    excerpt = _text(body.excerpt)
    matches = []
    titles = []
    for item in await agenda.entries(after=now()):
        title = _text(item.title)
        if title and title in excerpt:
            if any(title in previous or previous in title for previous in titles):
                raise HTTPException(
                    422, "일정을 구분할 수 없습니다. calendar_event_id를 지정하세요."
                )
            matches.append(item)
            titles.append(title)
    if not matches:
        raise HTTPException(422, "본인 일정을 먼저 저장하거나 calendar_event_id를 지정하세요.")
    return matches


async def _receipt(
    agenda: Agenda, item: AgendaEntry, notification_id: UUID, digest: str, occurred: datetime
) -> Receipt:
    at = now()
    end = item.window.start if item.window else item.deadline
    if end <= at:
        raise HTTPException(422, "이미 시작했거나 마감된 항목입니다.")
    if not item.inquiry:
        raise HTTPException(422, "원본 일정에 문의처와 희망 시간을 등록하세요.")
    current, events = await agenda.context(item.event_id, item.inquiry.windows)
    if current.revision != item.revision:
        raise HTTPException(409, "문의할 일정이 바뀌었습니다.")
    slots = tuple(
        slot
        for slot in item.inquiry.windows
        if at < slot.start and not any(overlaps(slot, event.window) for event in events)
    )
    if not slots:
        raise HTTPException(422, "일정과 겹치지 않는 미래의 희망 시간을 등록하세요.")
    return Receipt(
        event_id=uuid5(notification_id, str(item.event_id)),
        notification_id=notification_id,
        digest=digest,
        occurred_at=min(at, occurred),
        calendar_id=item.event_id,
        revision=item.revision,
        periods=Periods(original=item.window, windows=slots),
        review_at=at,
        # 제안의 마지막 참조일과 늦게 들어오는 통화 결과 재조회 기간을 모두 포함한다.
        expires_at=end.astimezone(UTC) + timedelta(days=1, hours=2),
    )


class Booking:
    def __init__(
        self,
        storage: Storage,
        store: BookingStore,
        outbox: BookingOutbox,
        phone: PhoneService | None,
    ):
        self.storage, self.store, self.outbox = storage, store, outbox
        self.phone = phone
        self.proposals = Proposals(self.store, now=now)
        self.registry = ProposalRegistry()
        self._phones: WeakValueDictionary[tuple[Scope, str], KatBookingPhone] = (
            WeakValueDictionary()
        )
        self._locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
        self.providers = CheckProviders(
            inputs=self.registry.lookup,
            now=now,
            model_mode=default_mode(),
            execution=ExecutionProviders(bind=self._bind, ready=self._ready),
            delivery=DeliveryProviders.with_store(handoff=outbox, store=store),
        )

    def _ready(self, owner: Scope, proposal_id: UUID) -> bool:
        return self.inquiry_ready

    @property
    def inquiry_ready(self) -> bool:
        settings = self.phone and self.phone.client.settings
        model_key = "OPENAI_API_KEY" if default_mode() == "openai" else "BEDROCK_PROJECT_ID"
        return bool(
            settings
            and settings.result_url
            and settings.result_secret
            and os.getenv(model_key, "").strip()
        )

    def _bind(self, action, view, decision, *, resource_id, target, **kwargs):
        phone = self._phones.get((action.scope, target.refs.contact_ref))
        return bool(
            phone
            and phone.bind(action, view, decision, resource_id=resource_id, target=target, **kwargs)
            and phone.resources.authorize(action, resource_id, target)
        )

    async def _register(self, rows, *, restoring=False):
        for row in rows:
            if not restoring and (row.proposal_expires <= now() or row.resolved_at):
                continue
            owner = Scope(user_id=row.user_id, assistant_id=row.assistant_id)
            try:
                self.registry.lookup(owner, row.proposal_id)
                continue
            except ProposalNotRegistered:
                pass
            agenda = Agenda(self.storage.store, owner)
            receipt = Receipt.read(row)
            resources = InquiryResources(
                agenda,
                owner,
                receipt,
                row.proposal_expires,
                row.conflict_event_id,
                row.conflict_revision,
                now,
            )
            # 원본을 지운 뒤에도 이미 발신한 통화는 원래 작업 ID로 결과만 조회할 수 있다.
            numbers = frozenset()
            try:
                item = await agenda.get(receipt.calendar_id)
            except ResourceReadError as exc:
                if exc.code != "not_found":
                    raise
            else:
                if item.revision == receipt.revision and item.inquiry:
                    numbers = frozenset({item.inquiry.phone_number})
            phone = KatBookingPhone(self.phone, owner, resources, inquiry_numbers=numbers, now=now)
            inputs = CheckInputs(
                proposals=self.proposals,
                resources=resources,
                calendar=resources,
                phone=phone,
                permissions=tuple,
                limits=resources.limits,
                current=resources.current,
            )
            self.registry.register(owner, row.proposal_id, inputs, expires_at=row.proposal_expires)
            self._phones[owner, resources.refs.contact_ref] = phone

    async def current(self, owner: Scope, proposal_id: UUID) -> bool:
        try:
            inputs = self.registry.lookup(owner, proposal_id)
        except ProposalNotRegistered:
            return False
        return inputs.current is not None and await inputs.current()

    async def _evaluate(self, owner: Scope, receipt: Receipt) -> None:
        original = receipt.periods.original
        agenda = Agenda(self.storage.store, owner)
        try:
            item, events = await agenda.context(
                receipt.calendar_id, (original,) if original else ()
            )
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
            item = None
        next_time = None
        if item and item.revision == receipt.revision and receipt.periods.windows[0].start > now():
            facts = NotificationFacts(
                subject=item.title,
                starts_at=original.start if original else None,
                deadline=item.deadline,
            )
            event = Event(
                scope=owner,
                event_id=receipt.event_id,
                resource_id=str(item.event_id),
                revision=str(item.revision),
                occurred_at=receipt.occurred_at,
                source="notification",
                event_type="notification",
                payload=facts.model_dump(mode="json"),
            )
            calendar = (
                CalendarSnapshot(
                    account_id=agenda.account, period=original, synced_at=now(), events=events
                )
                if original
                else None
            )
            next_time = self.proposals.review_at(facts, receipt.periods.windows[0].start)
            if next_time is None:
                await self.proposals.evaluate_calendar(
                    event, calendar, until=receipt.periods.windows[0].start
                )
                rows = await asyncio.to_thread(self.store.sources, owner, (receipt.event_id,))
                await self._register(rows)
                self.outbox.changed.set()
        await asyncio.to_thread(self.store.reviewed, owner, receipt, next_time)

    async def receive(self, owner: Scope, notice: IncomingNotification) -> Received:
        if not await asyncio.to_thread(self.store.registered, owner, notice.device_id):
            raise ResourceReadError("not_found")
        nid = uuid5(account_id(owner), str(notice.request_id))
        digest = hashlib.sha256(notice.model_dump_json().encode()).hexdigest()
        async with self._locks.setdefault(owner, asyncio.Lock()):
            receipts = await asyncio.to_thread(self.store.receive, owner, nid)
            if not receipts:
                if notice.occurred_at > now() + timedelta(minutes=1):
                    raise HTTPException(422, "알림이 도착한 시각을 확인하세요.")
                agenda = Agenda(self.storage.store, owner)
                new = [
                    await _receipt(agenda, item, nid, digest, notice.occurred_at)
                    for item in await _match(agenda, notice)
                ]
                receipts = await asyncio.to_thread(self.store.receive, owner, nid, tuple(new))
            if any(receipt.digest != digest for receipt in receipts):
                raise HTTPException(409, "같은 요청 ID에 다른 알림을 보낼 수 없습니다.")
            for receipt in receipts:
                if receipt.review_at and receipt.review_at <= now():
                    await self._evaluate(owner, receipt)
            rows = await asyncio.to_thread(
                self.store.sources, owner, tuple(r.event_id for r in receipts)
            )
            await self._register(rows)
            return Received(event_id=nid, proposal_ids=[row.proposal_id for row in rows])

    async def review_due(self):
        for owner, receipt in await asyncio.to_thread(self.store.due):
            try:
                async with self._locks.setdefault(owner, asyncio.Lock()):
                    await self._evaluate(owner, receipt)
            except (ResourceReadError, sa.exc.SQLAlchemyError, ValueError):
                logger.warning("예약 제안 재확인을 연기했습니다.")
                await asyncio.to_thread(
                    self.store.reviewed, owner, receipt, now() + timedelta(minutes=1)
                )

    async def run(self):
        while True:
            try:
                await self.review_due()
                await asyncio.to_thread(self.store.cleanup)
            except (sa.exc.SQLAlchemyError, ValueError):
                logger.warning("예약 알림 저장소를 확인하지 못했습니다.")
            await asyncio.sleep(30)


@asynccontextmanager
async def running(storage: Storage, phone: PhoneService | None):
    if not isinstance(storage.store, RuntimeStore):
        yield None
        return
    async with AsyncExitStack() as stack:
        engine = booking_database()
        stack.push_async_callback(asyncio.to_thread, engine.dispose)
        store = BookingStore(engine, now)
        try:
            await asyncio.to_thread(store.check_setup)
        except sa.exc.SQLAlchemyError:
            logger.error(
                "예약 DB를 열 수 없습니다. 0004_booking_delivery 적용과 계정 권한을 확인하세요."
            )
            yield None
            return
        senders = {}
        for platform, sender_type in (("ios", APNs), ("android", FCM)):
            if sender := sender_type.from_env():
                senders[platform] = sender
                stack.push_async_callback(sender.close)
        outbox = BookingOutbox(store, engine, senders)
        booking = Booking(storage, store, outbox, phone)
        outbox.current = booking.current
        await booking._register(await asyncio.to_thread(store.sources), restoring=True)
        workers = [asyncio.create_task(booking.run()), asyncio.create_task(outbox.run())]
        try:
            yield booking
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


router = APIRouter(
    tags=["예약 문의"],
    responses={
        404: {"description": "등록된 기기 또는 일정·제안이 없음"},
        409: {"description": "원본 변경 또는 요청 ID 충돌"},
        503: {"description": "예약 데이터 저장소 확인 실패"},
    },
)


async def _service(request: Request):
    if request.state.booking is None:
        raise HTTPException(503, "예약 저장소를 확인할 수 없습니다.")
    try:
        yield request.state.booking
    except ResourceReadError as exc:
        if exc.code in ("not_found", "revoked"):
            raise HTTPException(404, "기기 또는 일정·제안을 확인하세요.") from None
        raise HTTPException(503, "예약 근거를 확인하지 못했습니다.") from None


Service = Annotated[Booking, Depends(_service)]


@router.put("/devices/{device_id}", status_code=204, summary="기기 등록 또는 푸시 토큰 교체")
async def register(request: Request, booking: Service, device_id: UUID, body: DeviceRegistration):
    pattern = (
        r"(?:[a-fA-F0-9]{2}){16,2048}" if body.platform == "ios" else r"[A-Za-z0-9_:.=-]{16,4096}"
    )
    if body.push_token is not None and (
        not re.fullmatch(pattern, body.push_token)
        or body.push_token == request.headers.get("x-api-key")
    ):
        raise HTTPException(422, "기기 푸시 토큰을 확인하세요.")
    if body.platform == "ios" and body.push_token:
        body = body.model_copy(update={"push_token": body.push_token.lower()})
    await asyncio.to_thread(booking.store.register_device, request.state.scope, device_id, body)
    booking.outbox.changed.set()


@router.delete("/devices/{device_id}", status_code=204, summary="내 기기 등록 해제")
async def unregister(request: Request, booking: Service, device_id: UUID):
    await asyncio.to_thread(booking.store.unregister_device, request.state.scope, device_id)


@router.post("/notifications", status_code=202, summary="등록한 일정·마감에 관한 알림 접수")
async def receive(request: Request, booking: Service, body: IncomingNotification) -> Received:
    return await booking.receive(request.state.scope, body)


@router.get("/proposals", summary="아직 유효한 내 제안 조회")
async def proposals(request: Request, booking: Service) -> list[Proposal]:
    records = await asyncio.to_thread(booking.store.open_proposals, request.state.scope)
    return [
        record.proposal
        for record in records
        if await booking.current(request.state.scope, record.proposal.proposal_id)
    ]


@router.get("/proposals/{proposal_id}", summary="내 제안의 내용과 기한 조회")
async def get(request: Request, booking: Service, proposal_id: UUID) -> Proposal:
    proposal = await booking.proposals.get_proposal(request.state.scope, proposal_id)
    if proposal.expires_at <= now() or not await booking.current(request.state.scope, proposal_id):
        raise HTTPException(409, "제안이 만료되었거나 원본이 변경되었습니다.")
    return proposal
