"""시연용 제안·승인·결과를 같은 저장소에서 인계해 개발 기기에 전달한다."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import PushNotification, Scope
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey, HandoffReceipt
from app.proactivity.columns import UtcDateTime
from app.proactivity.store import Store, devices, pushes

from .demo_apns import DemoAPNs, InvalidDevice

log = logging.getLogger(__name__)


_sent = sa.Table(
    "demo_device_acceptance",
    sa.MetaData(),
    sa.Column("device", sa.Uuid, primary_key=True),
    sa.Column("kind", sa.String, primary_key=True),
    sa.Column("ref", sa.Uuid, primary_key=True),
    sa.Column("version", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("expires_at", UtcDateTime, nullable=False),
)


class DemoOutbox:
    supports_updates = True

    def __init__(self, owner: Scope, store: Store, engine: sa.Engine, sender: DemoAPNs | None):
        self.owner, self.store, self.engine = owner, store, engine
        self.sender = sender
        self.changed = asyncio.Event()

    def setup(self):
        _sent.create(self.engine, checkfirst=True)

    def _accepted(self, item):
        with self.engine.begin() as conn:
            conn.execute(_sent.delete().where(_sent.c.expires_at <= datetime.now(UTC)))
            return set(
                conn.scalars(
                    sa.select(_sent.c.device).where(
                        _sent.c.kind == item.push.kind,
                        _sent.c.ref == item.push.reference_id,
                        _sent.c.version == (item.result_version or 0),
                    )
                )
            )

    def _record(self, item, device):
        with self.engine.begin() as conn:
            conn.execute(
                _sent.insert().values(
                    device=device.device_id,
                    kind=item.push.kind,
                    ref=item.push.reference_id,
                    version=item.result_version or 0,
                    expires_at=item.push.expires_at,
                )
            )

    def _retire(self, device):
        # 전송 중 앱이 새 토큰을 등록했다면 이전 토큰의 거절로 새 등록을 지우지 않는다.
        with self.engine.begin() as conn:
            conn.execute(
                devices.delete().where(
                    devices.c.user_id == self.owner.user_id,
                    devices.c.assistant_id == self.owner.assistant_id,
                    devices.c.device_id == device.device_id,
                    devices.c.push_token == device.push_token,
                )
            )

    @property
    def lookup_until(self):
        return datetime.now(UTC) + timedelta(hours=2)

    def _find(self, key):
        with self.engine.connect() as conn:
            return conn.scalar(
                sa.select(pushes.c.expires_at).where(
                    pushes.c.user_id == self.owner.user_id,
                    pushes.c.assistant_id == self.owner.assistant_id,
                    pushes.c.kind == key.kind,
                    pushes.c.reference_id == key.reference_id,
                    pushes.c.result_version == (key.result_version or 0),
                )
            )

    async def lookup(self, scope: Scope, key: HandoffKey) -> HandoffReceipt:
        if scope != self.owner:
            raise ResourceReadError("not_found")
        expires = await asyncio.to_thread(self._find, key)
        return HandoffReceipt(
            key=key, status="accepted" if expires else "unknown", lookup_until=self.lookup_until
        )

    async def submit(self, scope: Scope, push: PushNotification, *, result_version: int | None):
        if scope != self.owner:
            raise ResourceReadError("not_found")
        key = HandoffKey(
            kind=push.kind, reference_id=push.reference_id, result_version=result_version
        )
        added = await asyncio.to_thread(
            self.store.add_push, scope, push, result_version=result_version
        )
        if not added and await asyncio.to_thread(self._find, key) != push.expires_at:
            return HandoffReceipt(key=key, status="rejected", lookup_until=self.lookup_until)
        self.changed.set()
        return HandoffReceipt(key=key, status="accepted", lookup_until=self.lookup_until)

    async def _flush(self):
        # 단일 워커에서 한 기기의 실패로 이미 접수된 다른 기기에 다시 보내지 않는다.
        queue = await asyncio.to_thread(self.store.unsent_pushes)
        for item in queue:
            if item.scope != self.owner:
                continue
            registered = await asyncio.to_thread(self.store.devices, self.owner)
            if not registered:
                continue
            accepted = await asyncio.to_thread(self._accepted, item)
            pending = False
            for device in registered:
                if device.device_id in accepted:
                    continue
                try:
                    if await self.sender.send(device.push_token, item.push):
                        await asyncio.to_thread(self._record, item, device)
                    else:
                        pending = True
                except InvalidDevice:
                    await asyncio.to_thread(self._retire, device)
                    pending = True
            if not pending:
                await asyncio.to_thread(self.store.mark_sent, item)

    async def run(self):
        if not self.sender:
            return
        while True:
            self.changed.clear()
            try:
                await self._flush()
            except SQLAlchemyError:
                log.warning("시연용 푸시 저장소를 확인하지 못했습니다.")
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=30)
            except TimeoutError:
                pass
