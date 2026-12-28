"""공용 개발 서버의 명시적 단일 소유자 시연. 원문으로 실제 일정을 추론하지 않는다."""

import asyncio
import hashlib
import os
import re
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid5

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel
from sqlalchemy.dialects.sqlite import insert

from app.contracts import DeviceRegistration, Event, IncomingNotification, Proposal, Scope
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import ProposalSource
from app.proactivity.columns import UtcDateTime
from app.proactivity.reasoning import Proposals, Reading
from app.proactivity.store import Store, metadata, proposals
from app.runtime.check_delivery import DeliveryProviders
from app.runtime.check_execution import ExecutionProviders
from app.runtime.check_registry import ProposalRegistry
from app.runtime.check_requests import CheckInputs, CheckProviders
from app.runtime.checks import ProposalNotRegistered

from .booking_phone import KatBookingPhone
from .demo_apns import DemoAPNs
from .demo_outbox import DemoOutbox
from .inquiry_demo import DemoInquiryModel, InquiryResources
from .phone import PhoneService

# 시연 전용 SQLite 파일에만 둔다. 원문이나 앱 이름은 저장하지 않는다.
_receipts = sa.Table(
    "demo_receipts",
    sa.MetaData(),
    sa.Column("event_id", sa.Uuid, primary_key=True),
    sa.Column("digest", sa.String(64), nullable=False),
    sa.Column("received_at", UtcDateTime, nullable=False),
)


def now():
    return datetime.now(UTC)


class Received(BaseModel):
    event_id: UUID
    proposal_ids: list[UUID]


class _ReadOnly:
    """전화 실행권은 Runtime이 관리한다. 일정 수정 실행권은 발급하지 않는다."""

    async def _deny(self, *args, **kwargs):
        raise ResourceReadError("revoked")

    try_claim = lookup = record_result = record_verification = _deny


class _ExampleReading:
    """시연용 두 주제는 사용자 본인의 일로 고정하고 외부 모델을 호출하지 않는다."""

    def with_structured_output(self, schema, **kwargs):
        if schema is not Reading:
            raise ValueError("시연에 없는 판단입니다.")
        reading = Reading(steering=False, mine="yes", minutes=30, events=[])
        return RunnableLambda(lambda _: {"parsed": reading, "raw": AIMessage(content="")})


class BookingDemo:
    def __init__(self, owner: Scope, number: str, path: Path, service: PhoneService):
        self.owner = owner
        self.resources = InquiryResources(owner, number, now)
        self.phone = KatBookingPhone(
            service, owner, self.resources, inquiry_numbers=frozenset({number}), now=now
        )
        # 서버가 소유한 별도 파일만 쓴다. 신규 생성 시 다른 사용자에게 읽기를 허용하지 않는다.
        path.touch(mode=0o600, exist_ok=True)
        self.engine = sa.create_engine(
            sa.URL.create("sqlite", database=str(path)), hide_parameters=True
        )
        self.store = Store(self.engine, now)
        self.proposals = Proposals(
            self.store, model=_ExampleReading(), now=now, max_lifetime=timedelta(minutes=30)
        )
        self.outbox = DemoOutbox(owner, self.store, self.engine, DemoAPNs.from_env())
        self.registry = ProposalRegistry()
        self.lock = asyncio.Lock()
        self.providers = CheckProviders(
            inputs=self.registry.lookup,
            now=now,
            mock_model=DemoInquiryModel,
            execution=ExecutionProviders(store=_ReadOnly(), bind=self._bind),
            delivery=DeliveryProviders.with_store(handoff=self.outbox, store=self.store),
        )

    def _bind(self, action, view, decision, *, resource_id, **kwargs):
        return self.phone.bind(
            action, view, decision, resource_id=resource_id, **kwargs
        ) and self.resources.authorize(action, resource_id)

    def _sources(self, events=None):
        query = sa.select(
            proposals.c.proposal_id, proposals.c.source, proposals.c.expires_at
        ).where(
            proposals.c.user_id == self.owner.user_id,
            proposals.c.assistant_id == self.owner.assistant_id,
            proposals.c.reference_until > now(),
        )
        if events is not None:
            query = query.where(proposals.c.event_id.in_(events))
        with self.engine.connect() as conn:
            return conn.execute(query.order_by(proposals.c.proposal_id)).all()

    def _register(self, rows, *, restoring=False):
        for pid, data, expires in rows:
            # 재시작 중에는 만료된 제안의 통화만 재조회할 수 있다. 재전송으로는 되살리지 않는다.
            if not restoring and expires <= now():
                continue
            try:
                self.registry.lookup(self.owner, pid)
                continue
            except ProposalNotRegistered:
                pass
            source = ProposalSource.model_validate(data)
            limits = self.resources.register(source, expires)
            inputs = CheckInputs(
                proposals=self.proposals,
                resources=self.resources,
                calendar=self.resources,
                phone=self.phone,
                permissions=tuple,
                limits=limits,
            )
            self.registry.register(self.owner, pid, inputs, expires_at=expires)

    def _init(self):
        metadata.create_all(self.engine)
        self.outbox.setup()
        _receipts.create(self.engine, checkfirst=True)
        return self._sources()

    @asynccontextmanager
    async def running(self):
        try:
            self._register(await asyncio.to_thread(self._init), restoring=True)
            worker = asyncio.create_task(self.outbox.run())
            try:
                yield
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
        finally:
            if self.outbox.sender:
                await self.outbox.sender.close()
            await asyncio.to_thread(self.engine.dispose)

    def _accept(self, eid, notice):
        digest = hashlib.sha256(notice.model_dump_json().encode()).hexdigest()
        received = now()
        with self.engine.begin() as conn:
            conn.execute(
                _receipts.delete().where(_receipts.c.received_at < received - timedelta(hours=2))
            )
            conn.execute(
                insert(_receipts)
                .values(event_id=eid, digest=digest, received_at=received)
                .on_conflict_do_nothing()
            )
            row = conn.execute(sa.select(_receipts).where(_receipts.c.event_id == eid)).one()
            if row.digest != digest:
                raise HTTPException(409, "같은 요청 ID에 다른 알림을 보낼 수 없습니다.")
            return row.received_at

    async def receive(self, notice: IncomingNotification):
        words = notice.excerpt.replace("건강 검진", "건강검진").split()
        if not words or len(set(words)) != len(words) or not set(words) <= {"치과", "건강검진"}:
            raise HTTPException(422, "시연에서는 치과와 건강검진 키워드만 받습니다.")
        if not timedelta(minutes=-1) <= now() - notice.occurred_at <= timedelta(hours=1):
            raise HTTPException(422, "시연 알림 수신 시각을 확인하세요.")
        eid = uuid5(self.owner.user_id, str(notice.request_id))
        async with self.lock:
            received = await asyncio.to_thread(self._accept, eid, notice)
            events = []
            for word in words:
                event_id = eid if len(words) == 1 else uuid5(eid, word)
                events.append(event_id)
                when = min(received, notice.occurred_at)
                facts, calendar = self.resources.example(word, when)
                event = Event(
                    scope=self.owner,
                    event_id=event_id,
                    resource_id=f"demo:{event_id}",
                    revision="1",
                    occurred_at=when,
                    source="notification",
                    event_type="notification",
                    payload=facts.model_dump(mode="json"),
                )
                await self.proposals.evaluate(
                    event, calendar.model_copy(update={"synced_at": now()})
                )
            rows = await asyncio.to_thread(self._sources, events)
            self._register(rows)
            self.outbox.changed.set()
            return Received(event_id=eid, proposal_ids=[row.proposal_id for row in rows])

    def router(self):
        async def require_owner(request: Request):
            if request.state.scope != self.owner:
                raise HTTPException(404, "시연 대상이 아닙니다.")

        api = APIRouter(dependencies=[Depends(require_owner)], tags=["예약 문의 시연"])

        @api.put("/devices/{device_id}", status_code=204)
        async def register(device_id: UUID, body: DeviceRegistration):
            if body.platform != "ios" or not re.fullmatch(
                r"(?:[a-fA-F0-9]{2}){16,2048}", body.push_token
            ):
                raise HTTPException(422, "시연용 iOS 푸시 토큰을 확인하세요.")
            await asyncio.to_thread(self.store.register_device, self.owner, device_id, body)
            self.outbox.changed.set()

        @api.delete("/devices/{device_id}", status_code=204)
        async def unregister(device_id: UUID):
            await asyncio.to_thread(self.store.unregister_device, self.owner, device_id)

        @api.post("/notifications", status_code=202)
        async def receive(body: IncomingNotification) -> Received:
            try:
                return await self.receive(body)
            except ResourceReadError:
                raise HTTPException(503, "시연 제안 저장을 확인하지 못했습니다.") from None

        @api.get("/proposals/{proposal_id}")
        async def get(proposal_id: UUID) -> Proposal:
            try:
                proposal = await self.proposals.get_proposal(self.owner, proposal_id)
            except ResourceReadError:
                raise HTTPException(404, "제안이 없습니다.") from None
            return proposal.model_copy(update={"message": "[시연] " + proposal.message})

        return api


def configured_demo(scope_for, service: PhoneService | None, *, shared_api: bool):
    owner, number, path = (
        os.getenv("HEARTS_BOOKING_DEMO_" + name, "").strip() for name in ("OWNER", "NUMBER", "DB")
    )
    if not any((owner, number, path)):
        return None
    if not (
        shared_api
        and owner
        and number
        and Path(path).is_absolute()
        and service
        and service.client.settings.result_url
        and service.client.settings.result_secret
    ):
        raise ValueError(
            "예약 시연에는 공용 키 API, 소유자, 팀원 번호, 전용 DB 절대 경로와 KAT 결과 수신 설정이 필요합니다."
        )
    return BookingDemo(scope_for("api", owner), number, Path(path), service)
