"""제안·승인·결과를 같은 저장소에서 인계해 각 소유자의 기기로 전달한다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

import sqlalchemy as sa
from psycopg import Error as PsycopgError
from sqlalchemy.exc import SQLAlchemyError

from app.contracts import PushNotification, Scope
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey, HandoffReceipt
from app.proactivity.booking_store import BookingStore
from app.proactivity.store import _owned, pushes
from app.runtime.check_store import CheckConflict, CheckCorrupt

from .apns import APNs
from .fcm import FCM
from .push_failure import SendFailed

log = logging.getLogger(__name__)
_SEND_TIMEOUT = 15
_STORAGE_ERRORS = (ResourceReadError, SQLAlchemyError, PsycopgError, TimeoutError, ConnectionError)


class Sender(Protocol):
    async def send(self, token: str, push: PushNotification, /) -> bool: ...


class BookingOutbox:
    supports_updates = True

    def __init__(self, store: BookingStore, engine: sa.Engine, senders: dict[str, Sender]):
        self.store, self.engine = store, engine
        self.senders = senders
        self.current: Callable[[Scope, UUID], Awaitable[bool]] | None = None
        self.pending_views = None
        self.changed = asyncio.Event()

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

    async def _send(self, sender, device, push, limit) -> str:
        """시도의 결과를 돌려준다. 접수되지 않았으면 설정 오류와 장애를 구분할 이유를 남긴다."""
        try:
            async with asyncio.timeout(limit):
                await sender.send(device.push_token, push)
            return "accepted"
        except SendFailed as exc:
            failure, outcome = exc, exc.outcome
        except TimeoutError:
            failure, outcome = SendFailed(code="timeout"), "unknown"
        # 토큰, 사용자, 기기, 알림의 식별자는 적지 않는다.
        log.warning(
            "푸시 전송 실패 (%s, HTTP %s, %s), 처리: %s",
            device.platform,
            failure.status or "-",
            failure.code,
            outcome,
        )
        return outcome

    async def _flush(self):
        for item in await asyncio.to_thread(self.store.unsent_pushes):
            registered = await asyncio.to_thread(self.store.devices, item.scope)
            if not any(device.push_token for device in registered):
                continue
            for device in registered:
                sender = self.senders.get(device.platform)
                if not device.push_token or not sender:
                    continue
                try:
                    if not await self._deliverable(item):
                        break
                except (CheckConflict, CheckCorrupt, *_STORAGE_ERRORS):
                    log.warning("원본을 읽을 수 없어 해당 알림을 보류했습니다.")
                    break
                claim = await asyncio.to_thread(self.store.claim, item, device)
                if claim is None:
                    continue
                attempt, retry_at = claim
                remaining = (retry_at - datetime.now(UTC)).total_seconds()
                if remaining <= 0:
                    continue
                limit = min(_SEND_TIMEOUT, remaining)
                outcome = await self._send(sender, device, item.push, limit)
                if outcome == "unknown":
                    # 접수 여부를 모르면 다른 워커도 재시도 시각까지 기다린다.
                    continue
                await asyncio.to_thread(self.store.finish_delivery, item, device, attempt, outcome)
            await asyncio.to_thread(self.store.mark_delivered, item)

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
