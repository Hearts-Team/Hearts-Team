"""제안·승인·결과를 같은 저장소에서 인계해 각 소유자의 기기로 전달한다."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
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

from .push_failure import SendFailed

log = logging.getLogger(__name__)
_SEND_TIMEOUT = 15
_PAUSE = 10 * 60
type Queue = Callable[[sa.Connection], object]
_STORAGE_ERRORS = (ResourceReadError, SQLAlchemyError, PsycopgError, TimeoutError, ConnectionError)


class Sender(Protocol):
    async def send(self, token: str, push: PushNotification, /) -> None: ...


class BookingOutbox:
    supports_updates = True

    def __init__(self, store: BookingStore, engine: sa.Engine, senders: dict[str, Sender]):
        self.store, self.engine = store, engine
        self.senders = senders
        self.current: Callable[[Scope, UUID], Awaitable[bool]] | None = None
        self.pending_views = None
        # 메일 알림이 아직 유효한가. 연결을 끊거나 새 알림이 대신하면 거짓이다.
        self.mail_notice: Callable[[Scope, UUID], bool] | None = None
        self.changed = asyncio.Event()
        # 설정이 잘못된 플랫폼을 다시 시도할 시각. 키를 고치고 서버를 켜면 바로 보내도록 저장하지 않는다.
        self._paused: dict[str, float] = {}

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

    async def announce(
        self, scope: Scope, push: PushNotification, record: Callable[[Queue], bool]
    ) -> bool:
        """record가 알림의 내용을 저장하는 트랜잭션에 발송 요청도 넣는다. 저장하지 않았으면 거짓이다."""

        def queue(conn: sa.Connection) -> object:
            return self.store.queue_push(conn, scope, push)

        saved = await asyncio.to_thread(record, queue)
        if saved:
            self.changed.set()
        return saved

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
        if push.kind == "mail":
            return self.mail_notice is not None and await asyncio.to_thread(
                self.mail_notice, item.scope, push.reference_id
            )
        if push.kind == "approval":
            if self.pending_views is None:
                return False
            return any(
                view.approval.approval_id == push.reference_id
                for view in await self.pending_views(item.scope)
            )
        return await asyncio.to_thread(self._latest_result, item)

    async def _send(self, sender, device, push, limit) -> SendFailed | None:
        """접수되지 않았으면 이유를 남기고 돌려준다."""
        try:
            async with asyncio.timeout(limit):
                await sender.send(device.push_token, push)
            return None
        except SendFailed as exc:
            failure = exc
        except TimeoutError:
            failure = SendFailed(code="timeout", outcome="unknown")
        # 토큰, 사용자, 기기, 알림의 식별자는 적지 않는다.
        log.log(
            logging.ERROR if failure.outcome == "config" else logging.WARNING,
            "푸시 전송 실패 (%s, HTTP %s, %s), 처리: %s",
            device.platform,
            failure.status or "-",
            failure.code,
            failure.outcome,
        )
        return failure

    async def _flush(self):
        for item in await asyncio.to_thread(self.store.unsent_pushes):
            registered = await asyncio.to_thread(self.store.devices, item.scope)
            # iOS 앱은 아직 메일 알림을 모른다. 보내면 눌러도 볼 내용이 없는 안내만 뜬다.
            only = "android" if item.push.kind == "mail" else None
            if only:
                registered = [device for device in registered if device.platform == only]
            if not any(device.push_token for device in registered):
                continue
            for device in registered:
                try:
                    if not await self._deliver(item, device):
                        break
                except _STORAGE_ERRORS:
                    raise
                except Exception as exc:
                    # 한 기기의 예상하지 못한 오류로 뒤의 전송까지 멈추지 않는다.
                    log.error("푸시 처리 실패 (%s)", type(exc).__name__)
            await asyncio.to_thread(self.store.mark_delivered, item, only)

    async def _deliver(self, item, device) -> bool:
        """알림을 보낼 때가 지났거나 원본을 읽을 수 없으면 False를 돌려준다."""
        sender = self.senders.get(device.platform)
        if not device.push_token or not sender:
            return True
        if monotonic() < self._paused.get(device.platform, 0):
            return True
        try:
            if not await self._deliverable(item):
                return False
        except (CheckConflict, CheckCorrupt, *_STORAGE_ERRORS):
            log.warning("원본을 읽을 수 없어 해당 알림을 보류했습니다.")
            return False
        claim = await asyncio.to_thread(self.store.claim, item, device)
        if claim is None:
            return True
        attempt, retry_at = claim
        remaining = (retry_at - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return True
        failure = await self._send(sender, device, item.push, min(_SEND_TIMEOUT, remaining))
        outcome = failure.outcome if failure else "accepted"
        if outcome == "unknown":
            # 접수 여부를 모르면 다른 워커도 재시도 시각까지 기다린다.
            return True
        if outcome == "config":
            self._paused[device.platform] = monotonic() + _PAUSE
        wait = {"least": failure.least, "after": failure.after} if failure else {}
        await asyncio.to_thread(self.store.finish_delivery, item, device, attempt, outcome, **wait)
        return True

    async def run(self):
        if not self.senders:
            return
        while True:
            self.changed.clear()
            try:
                await self._flush()
            except _STORAGE_ERRORS:
                log.warning("푸시 저장소를 확인하지 못했습니다.")
            except Exception as exc:
                log.error("푸시 확인 실패 (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=30)
            except TimeoutError:
                pass
