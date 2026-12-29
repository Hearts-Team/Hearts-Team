"""알림을 인증한 소유자의 Hearts 일정에 연결하고 승인된 문의와 확정만 전화 서비스에 넘긴다."""

import asyncio
import hashlib
import logging
import re
import unicodedata
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid5
from weakref import WeakValueDictionary

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from psycopg import Error as PsycopgError
from pydantic import BaseModel

from app.contracts import (
    Action,
    CalendarSnapshot,
    DeviceRegistration,
    Event,
    IncomingNotification,
    NotificationFacts,
    Proposal,
    Scope,
)
from app.contracts.agenda import AgendaEntry
from app.contracts.booking import TargetRefs
from app.contracts.operations import ResourceReadError
from app.core.config import (
    BedrockConfig,
    BedrockConfigError,
    OpenAIConfigError,
    bedrock_preset,
    default_mode,
    openai_api_key,
)
from app.core.database import booking_database
from app.integration.agenda import Agenda, account_id
from app.memory.idempotency import PersistentOperationStore
from app.proactivity.booking_store import BookingStore, Periods, Receipt
from app.proactivity.reasoning import Proposals
from app.runtime.check_delivery import DeliveryProviders
from app.runtime.check_execution import ExecutionProviders
from app.runtime.check_registry import ProposalRegistry
from app.runtime.check_requests import CheckInputs, CheckProviders
from app.runtime.checkpoint import RuntimeStore, Storage
from app.runtime.checks import CheckContext, ProposalNotRegistered, overlaps

from .apns import APNs
from .booking_outbox import BookingOutbox
from .booking_phone import KatBookingPhone
from .fcm import FCM
from .inquiry import InquiryResources
from .phone import PhoneService

logger = logging.getLogger(__name__)
_REVIEW_ERRORS = (
    ResourceReadError,
    sa.exc.SQLAlchemyError,
    PsycopgError,
    ValueError,
    TimeoutError,
    ConnectionError,
)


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
        if not item.inquiry:
            continue
        title = _text(item.title)
        if title and title in excerpt:
            if any(title in previous or previous in title for previous in titles):
                raise HTTPException(
                    422, "일정을 구분할 수 없습니다. calendar_event_id를 지정하세요."
                )
            matches.append(item)
            titles.append(title)
    if not matches:
        raise HTTPException(
            422, "문의처와 희망 시간이 있는 본인 일정 또는 calendar_event_id를 확인하세요."
        )
    return matches


def _available(windows, events, at):
    return tuple(
        slot
        for slot in windows
        if at < slot.start and not any(overlaps(slot, event.window) for event in events)
    )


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
    if not _available(item.inquiry.windows, events, at):
        raise HTTPException(422, "일정과 겹치지 않는 미래의 희망 시간을 등록하세요.")
    return Receipt(
        event_id=uuid5(notification_id, str(item.event_id)),
        notification_id=notification_id,
        digest=digest,
        occurred_at=min(at, occurred),
        calendar_id=item.event_id,
        revision=item.revision,
        periods=Periods(original=item.window, windows=item.inquiry.windows),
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
        operations: PersistentOperationStore | None,
    ):
        self.storage, self.store, self.outbox = storage, store, outbox
        self.phone = phone
        self.operations = operations
        self.proposals = Proposals(self.store, now=now)
        self.registry = ProposalRegistry()
        self._phones: WeakValueDictionary[tuple[Scope, str], KatBookingPhone] = (
            WeakValueDictionary()
        )
        self._locks: WeakValueDictionary[Scope, asyncio.Lock] = WeakValueDictionary()
        self.providers = CheckProviders(
            inputs=self.registry.lookup,
            load=self._load,
            register=self._register,
            now=now,
            model_mode=default_mode(),
            execution=ExecutionProviders(
                store=operations, bind=self._bind, ready=self._ready, wait_report=self._wait_report
            ),
            delivery=DeliveryProviders.with_store(handoff=outbox, store=store),
        )

    def _ready(self, owner: Scope, proposal_id: UUID) -> bool:
        return self.inquiry_ready

    @property
    def inquiry_ready(self) -> bool:
        settings = self.phone and self.phone.client.settings
        if not (settings and settings.result_url and settings.result_secret):
            return False
        # 잘못된 모델 설정으로 접수한 뒤 제안을 보류하지 않도록 생성 시점과 같은 검사를 한다.
        try:
            if self.providers.model_mode == "bedrock":
                BedrockConfig.from_env(preset=bedrock_preset())
            else:
                openai_api_key()
        except (BedrockConfigError, OpenAIConfigError):
            return False
        return True

    def _bind(self, action, view, decision, *, resource_id, target, **kwargs):
        phone = self._phones.get((action.scope, target.refs.contact_ref))
        return bool(
            phone
            and phone.bind(action, view, decision, resource_id=resource_id, target=target, **kwargs)
            and phone.resources.authorize(action, resource_id, target)
        )

    async def _wait_report(self, action: Action) -> None:
        if self.phone:
            await self.phone.wait_report(action.operation_id)

    async def _source(self, owner: Scope, proposal_id: UUID) -> InquiryResources:
        try:
            rows = await asyncio.to_thread(self.store.sources, owner, proposal_id=proposal_id)
        except sa.exc.SQLAlchemyError:
            raise ResourceReadError("unavailable") from None
        if not rows:
            raise ProposalNotRegistered
        (row,) = rows
        receipt = Receipt.read(row)
        if not receipt.periods.windows:
            # 문의처를 모르는 접수는 아직 다루지 않는다. 그것을 저장하는 다음 버전에서 이 버전으로
            # 되돌려도 제안 조회와 푸시 전송이 멈추지 않게 한다.
            raise ResourceReadError("revoked")
        return InquiryResources(
            Agenda(self.storage.store, owner),
            owner,
            receipt,
            row.proposal_expires,
            row.conflict_event_id,
            row.conflict_revision,
            now,
            lambda: self.storage.evidence_changed(owner),
        )

    async def _load(self, owner: Scope, proposal_id: UUID) -> CheckInputs:
        resources = await self._source(owner, proposal_id)
        # 원본이 없어도 이미 발신한 통화는 작업 ID로 결과를 재조회할 수 있다.
        receipt = resources.receipt
        numbers = frozenset()
        single_window = False
        try:
            item = await resources.agenda.get(receipt.calendar_id)
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
        else:
            if item.revision == receipt.revision and item.inquiry:
                numbers = frozenset({item.inquiry.phone_number})
                if self.phone and numbers <= self.phone.client.settings.confirm_numbers:
                    resources.allow_confirm()
                    if self.operations:
                        resources.allow_calendar()
                # 여러 희망 시간 중 겹치지 않는 하나만 남은 경우는 단일 문의가 아니다.
                single_window = (
                    len(item.inquiry.windows) == 1
                    and item.inquiry.windows == resources.limits.windows
                )
        phone = KatBookingPhone(self.phone, owner, resources, inquiry_numbers=numbers, now=now)

        def inquiry_target(ctx: CheckContext) -> TargetRefs | None:
            # 등록한 원본과 같은 문의 전용 발신부에만 적용한다. 연락처 값은 보관하지 않는다.
            source = ctx.basis.source
            if (
                ctx.owner == owner
                and ctx.account == resources.account
                and ctx.limits == resources.limits
                and ctx.basis.proposal.proposal_id == proposal_id
                and source
                and source.source == "notification"
                and source.event_id == receipt.event_id
                and source.resource_id == resources.resource_id
                and source.revision == str(receipt.revision)
                and ctx.basis.problem_started_at == source.occurred_at == receipt.occurred_at
                and self._phones.get((owner, resources.refs.contact_ref)) is phone
            ):
                return resources.refs
            return None

        return CheckInputs(
            proposals=self.proposals,
            resources=resources,
            calendar=resources,
            phone=phone,
            permissions=tuple,
            limits=resources.limits,
            current=resources.current,
            inquiry_target=inquiry_target
            if self.phone and (single_window or resources.confirm)
            else None,
            offer_both=resources.confirm,
        )

    def _register(
        self, owner: Scope, proposal_id: UUID, inputs: CheckInputs, restoring: bool
    ) -> None:
        # 복원한 입력은 기존 실행에만 쓴다. 대기·재조회가 끝나면 다음 복구에 자리를 돌려준다.
        self.registry.register(owner, proposal_id, inputs, expires_at=now() if restoring else None)
        self._phones[owner, inputs.resources.refs.contact_ref] = inputs.phone

    async def current(self, owner: Scope, proposal_id: UUID) -> bool:
        # 목록·상세·푸시는 조회 전용이다. 실행 등록 공간이 가득 차도 판단할 수 있다.
        try:
            resources = await self._source(owner, proposal_id)
            if not await resources.current():
                return False
            evidence = await self.proposals.inspect(owner, proposal_id)
            return evidence.state == "active" and evidence.hold_state == "clear"
        except ResourceReadError as exc:
            if exc.code in ("not_found", "revoked"):
                return False
            raise

    async def _evaluate(self, owner: Scope, receipt: Receipt) -> None:
        if not receipt.periods.windows:
            return  # 확인 시각을 그대로 두어 다음 버전이 이어서 본다.
        original = receipt.periods.original
        agenda = Agenda(self.storage.store, owner)
        try:
            item, events = await agenda.context(
                receipt.calendar_id, receipt.periods.windows + ((original,) if original else ())
            )
        except ResourceReadError as exc:
            if exc.code != "not_found":
                raise
            item = None
        next_time = None
        if item and item.revision == receipt.revision:
            # 재기동 사이 지나간 구간이나 다른 일정이 차지한 구간은 제시하지 않는다.
            at = now()
            slots = _available(receipt.periods.windows, events, at)
            if not slots:
                last = receipt.periods.windows[-1].start
                retry = min(last, at + timedelta(minutes=5)) if at < last else None
                await asyncio.to_thread(self.store.reviewed, owner, receipt, retry)
                return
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
            next_time = self.proposals.review_at(facts, slots[0].start)
            if next_time is None:
                periods = Periods(original=original, windows=slots)
                if await asyncio.to_thread(self.store.prepare_offer, owner, receipt, periods):
                    await self.proposals.evaluate_calendar(event, calendar, until=slots[0].start)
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
            return Received(event_id=nid, proposal_ids=[row.proposal_id for row in rows])

    async def review_due(self):
        for owner, receipt in await asyncio.to_thread(self.store.due):
            try:
                async with self._locks.setdefault(owner, asyncio.Lock()):
                    await self._evaluate(owner, receipt)
            except _REVIEW_ERRORS:
                logger.warning("예약 제안 재확인을 연기했습니다.")
                await asyncio.to_thread(
                    self.store.reviewed, owner, receipt, now() + timedelta(minutes=1)
                )

    @asynccontextmanager
    async def delivering(self, checks):
        # 이전 실행 복원이 끝난 뒤부터 전송한다. 종료 시에는 승인 검증보다 워커를 먼저 닫는다.
        self.outbox.pending_views = checks.pending_views
        workers = [asyncio.create_task(self.run()), asyncio.create_task(self.outbox.run())]
        try:
            yield
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def run(self):
        while True:
            try:
                await self.review_due()
                await asyncio.to_thread(self.store.cleanup)
                if self.operations:
                    await self.operations.delete_expired()
            except _REVIEW_ERRORS:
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
                "예약 DB를 열 수 없습니다. 0005_device_claims 적용과 계정 권한을 확인하세요."
            )
            yield None
            return
        # LangGraph 표와 같은 계정이 같은 스키마에 만든다. 실패해도 문의와 확정 전화는 계속한다.
        operations = PersistentOperationStore(storage.store.conn)
        try:
            await operations.setup()
        except (PsycopgError, TimeoutError):
            logger.error(
                "일정 실행권 저장소를 열 수 없습니다. 예약을 확정해도 일정은 옮기지 않습니다."
            )
            operations = None
        senders = {}
        for platform, sender_type in (("ios", APNs), ("android", FCM)):
            if sender := sender_type.from_env():
                senders[platform] = sender
                stack.push_async_callback(sender.close)
        outbox = BookingOutbox(store, engine, senders)
        booking = Booking(storage, store, outbox, phone, operations)
        outbox.current = booking.current
        yield booking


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
