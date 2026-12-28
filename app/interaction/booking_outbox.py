"""제안·승인·결과를 같은 저장소에서 인계해 각 소유자의 기기로 전달한다."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from psycopg import Error as PsycopgError
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import PushNotification, Scope
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey, HandoffReceipt
from app.proactivity.store import Store, _insert, _owned, _owner, accepted_devices, devices, pushes
from app.runtime.check_store import CheckConflict, CheckCorrupt

from .apns import APNs, InvalidDevice
from .fcm import FCM

log = logging.getLogger(__name__)
_STORAGE_ERRORS = (ResourceReadError, SQLAlchemyError, PsycopgError, TimeoutError, ConnectionError)


class BookingOutbox:
    supports_updates = True

    def __init__(self, store: Store, engine: sa.Engine, senders: dict[str, APNs | FCM]):
        self.store, self.engine = store, engine
        self.senders = senders
        self.current = None
        self.pending_views = None
        self.changed = asyncio.Event()

    def _accepted(self, item):
        with self.engine.connect() as conn:
            table = accepted_devices
            return set(
                conn.scalars(
                    sa.select(table.c.device_id).where(
                        _owned(table, item.scope),
                        table.c.kind == item.push.kind,
                        table.c.reference_id == item.push.reference_id,
                        table.c.result_version == (item.result_version or 0),
                    )
                )
            )

    def _record(self, item, device):
        with self.engine.begin() as conn:
            conn.execute(
                _insert(conn, accepted_devices)
                .values(
                    **_owner(item.scope),
                    device_id=device.device_id,
                    kind=item.push.kind,
                    reference_id=item.push.reference_id,
                    result_version=item.result_version or 0,
                    expires_at=item.push.expires_at,
                )
                .on_conflict_do_nothing()
            )

    def _retire(self, scope, device):
        # 전송 중 앱이 새 토큰을 등록했다면 이전 토큰의 거절로 새 등록을 지우지 않는다.
        with self.engine.begin() as conn:
            conn.execute(
                devices.update()
                .values(push_token=None)
                .where(
                    devices.c.user_id == scope.user_id,
                    devices.c.assistant_id == scope.assistant_id,
                    devices.c.device_id == device.device_id,
                    devices.c.push_token == device.push_token,
                )
            )

    @property
    def lookup_until(self):
        return datetime.now(UTC) + timedelta(hours=2)

    def _find(self, scope, key):
        with self.engine.connect() as conn:
            return conn.scalar(
                sa.select(pushes.c.expires_at).where(
                    pushes.c.user_id == scope.user_id,
                    pushes.c.assistant_id == scope.assistant_id,
                    pushes.c.kind == key.kind,
                    pushes.c.reference_id == key.reference_id,
                    pushes.c.result_version == (key.result_version or 0),
                )
            )

    async def lookup(self, scope: Scope, key: HandoffKey) -> HandoffReceipt:
        expires = await asyncio.to_thread(self._find, scope, key)
        return HandoffReceipt(
            key=key, status="accepted" if expires else "unknown", lookup_until=self.lookup_until
        )

    async def submit(self, scope: Scope, push: PushNotification, *, result_version: int | None):
        key = HandoffKey(
            kind=push.kind, reference_id=push.reference_id, result_version=result_version
        )
        added = await asyncio.to_thread(
            self.store.add_push, scope, push, result_version=result_version
        )
        if not added and await asyncio.to_thread(self._find, scope, key) != push.expires_at:
            return HandoffReceipt(key=key, status="rejected", lookup_until=self.lookup_until)
        self.changed.set()
        return HandoffReceipt(key=key, status="accepted", lookup_until=self.lookup_until)

    def _latest_result(self, item):
        with self.engine.connect() as conn:
            return (
                conn.scalar(
                    sa.select(sa.func.max(pushes.c.result_version)).where(
                        _owned(pushes, item.scope),
                        pushes.c.kind == "result",
                        pushes.c.reference_id == item.push.reference_id,
                    )
                )
                == item.result_version
            )

    async def _deliverable(self, item):
        # 토큰이 나중에 등록되거나 연결이 회복된 시점에도 유효한 안내만 보낸다.
        push = item.push
        if push.kind == "proposal":
            return self.current is not None and await self.current(item.scope, push.reference_id)
        if push.kind == "approval":
            if self.pending_views is None:
                return False
            return any(
                view.approval.approval_id == push.reference_id
                for view in await self.pending_views(item.scope)
            )
        return await asyncio.to_thread(self._latest_result, item)

    async def _flush(self):
        # 단일 워커에서 한 기기의 실패로 이미 접수된 다른 기기에 다시 보내지 않는다.
        queue = await asyncio.to_thread(self.store.unsent_pushes)
        for item in queue:
            registered = [
                device
                for device in await asyncio.to_thread(self.store.devices, item.scope)
                if device.push_token
            ]
            if not registered:
                continue
            try:
                if not await self._deliverable(item):
                    continue
            except (CheckConflict, CheckCorrupt, *_STORAGE_ERRORS):
                log.warning("원본을 읽을 수 없어 해당 알림을 보류했습니다.")
                continue
            accepted = await asyncio.to_thread(self._accepted, item)
            pending = False
            for device in registered:
                if device.device_id in accepted:
                    continue
                sender = self.senders.get(device.platform)
                if not sender:
                    pending = True
                    continue
                # 다른 기기 전송을 기다리는 사이 해제·토큰 교체·계정 변경이 있었는지 다시 본다.
                if device not in await asyncio.to_thread(self.store.devices, item.scope):
                    pending = True
                    continue
                try:
                    if await sender.send(device.push_token, item.push):
                        await asyncio.to_thread(self._record, item, device)
                    else:
                        pending = True
                except InvalidDevice:
                    await asyncio.to_thread(self._retire, item.scope, device)
                    pending = True
            if not pending:
                await asyncio.to_thread(self.store.mark_sent, item)

    async def run(self):
        if not self.senders:
            return
        while True:
            self.changed.clear()
            try:
                await self._flush()
            except _STORAGE_ERRORS:
                log.warning("푸시 저장소를 확인하지 못했습니다.")
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=30)
            except TimeoutError:
                pass
