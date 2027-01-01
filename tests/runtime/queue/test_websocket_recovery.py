"""공개 위치를 복구할 때 실제 WebSocket 메시지 전체의 전송 한도를 적용한다."""

import asyncio
from time import monotonic
from uuid import uuid4

import pytest

from app.runtime.queue.store import one
from app.runtime.queue.views import Views
from app.websocket_v1 import encode_message
from app.websocket_v1.messages import Cursor, Subscribe
from app.websocket_v1.recovery import recover

from .helpers import database
from .test_store import actor, park, request
from .test_views import grant

pytestmark = pytest.mark.runtime_db


def test_resubscribe_counts_utf8_frames_and_never_consumes_or_exposes_a_hidden_wait(reopen):
    async def check():
        async with database(reopen) as (writer, reader):
            scope, rights = actor(), grant()
            views = Views(reader, lambda *_: rights)
            rid = (await writer.direct(scope, request())).run_id

            async def resume(previous=None, limit=16384):
                after = None
                if previous:
                    after = Cursor(run_id=str(rid), view_id=previous.view_id, seq=previous.through)
                # 새 구독 ID의 UTF-8 크기는 매번 같지만 문자 수보다 크다.
                sub = Subscribe(
                    type="subscribe", run_id=str(rid), sub_id=f"화면-{uuid4()}", after=after
                )
                frames = await recover(
                    views, scope, sub, max_bytes=limit, deadline=monotonic() + 10
                )
                assert all(f.run_id == sub.run_id and f.sub_id == sub.sub_id for f in frames)
                return frames

            (first,) = await resume()
            assert first.mode == "snapshot" and first.through == 0
            wait, choice, checkpoint = await park(writer, rid, "approval")
            before = await writer.snapshot(scope, rid)
            events = await writer.events(scope, rid)

            event, current = await resume(first)
            assert event.kind == "agent" and event.seq == current.through == 1
            assert current.mode == "replay" and current.view_id == first.view_id
            assert current.view.status == "waiting_approval"
            approval = current.view.approval
            assert approval.approval_id == str(wait) and approval.expires_at
            wire = [encode_message(frame, sender="server") for frame in (event, current)]
            assert all(str(choice) not in text and str(checkpoint) not in text for text in wire)

            (unchanged,) = await resume(current)
            assert unchanged.mode == "replay" and unchanged.through == current.through
            assert unchanged.view.approval == approval

            size = sum(len(text.encode("utf-8")) for text in wire)
            repeated, exact = await resume(first, size)
            assert repeated.seq == event.seq and exact.mode == "replay"
            (reset,) = await resume(first, size - 1)
            assert reset.mode == "snapshot" and reset.view_id != first.view_id
            assert reset.through == 0 and reset.view.approval == approval

            rights = rights.model_copy(update={"interactive": False})
            (limited,) = await resume(reset)
            assert limited.mode == "snapshot" and limited.view_id != reset.view_id
            assert limited.view.status == "running" and limited.view.approval is None
            assert str(wait) not in encode_message(limited, sender="server")
            assert await writer.snapshot(scope, rid) == before
            assert await writer.events(scope, rid) == events
            async with writer.transaction() as cur:
                assert (
                    await one(cur, "SELECT 1 FROM runtime.rt_ticket WHERE run_id=%s", (rid,))
                    is None
                )

    asyncio.run(check())
