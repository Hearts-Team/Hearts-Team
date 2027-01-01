"""재구독은 승인·결과 본문 대신 같은 공개 화면의 허용된 위치만 보낸다."""

from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.contracts import Scope
from app.runtime.queue import views
from app.runtime.queue.commands import Rejected
from app.websocket_v1 import InvalidMessage, encode_message, validate_message
from app.websocket_v1.messages import Cursor, Subscribe
from app.websocket_v1.recovery import recover, send_recovery
from app.websocket_v1.transport import TransportClosed

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def subscription():
    run_id = str(uuid4())
    return Subscribe(
        type="subscribe",
        run_id=run_id,
        sub_id="새 화면",
        after=Cursor(run_id=run_id, view_id=str(uuid4()), seq=8),
    )


class Source:
    """DB의 최종 판정 전에는 후보를 보내지 않는지 확인하기 위한 대역."""

    def __init__(self, sub, events=(), **view):
        self.scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        self.options = dict(max_bytes=65536, deadline=monotonic() + 10)
        self.snapshot = views.Sync(
            run_id=UUID(sub.run_id),
            view_id=uuid4(),
            through=0,
            mode="snapshot",
            status=view.pop("status", "running"),
            revision=6,
            **view,
        )
        self.cursor = views.Cursor(
            run_id=UUID(sub.run_id), view_id=UUID(sub.after.view_id), seq=sub.after.seq
        )
        self.candidate = self.snapshot.model_copy(
            update={
                "mode": "replay",
                "view_id": self.cursor.view_id,
                "through": self.cursor.seq + len(events),
                "events": tuple(events),
            }
        )
        self.deny = False

    async def recover(self, scope, run_id, cursor, *, replay):
        assert scope == self.scope and run_id == self.cursor.run_id
        if cursor is None:
            return self.snapshot
        assert cursor == self.cursor
        size = replay.encoded_size(self.candidate)
        if self.deny:
            raise Rejected(403, "FORBIDDEN")
        if size is None or size > replay.max_bytes or monotonic() >= replay.deadline:
            return self.snapshot
        return self.candidate


def agent(seq):
    return views.Position(seq=seq, revision=5, kind="agent", status="running")


class Transport:
    def __init__(self):
        self.write = AsyncMock()

    async def send(self, message, *, before_write):
        await before_write()
        await self.write(message)


async def test_full_window_does_not_hold_back_sync_or_reuse_an_old_action(subscription):
    wait = uuid4()
    expires = datetime.now(UTC) + timedelta(minutes=3)
    source = Source(
        subscription,
        [agent(n) for n in range(9, 73)],
        status="waiting_clarification",
        wait_id=wait,
        expires_at=expires,
    )
    transport = Transport()
    allowed = AsyncMock(return_value=True)
    sync = await send_recovery(
        transport, source, source.scope, subscription, allowed=allowed, **source.options
    )
    sent = [call.args[0] for call in transport.write.await_args_list]
    assert len(sent) == allowed.await_count == 65
    assert [event.seq for event in sent[:-1]] == list(range(9, 73))
    assert {event.revision for event in sent[:-1]} == {5}
    assert sent[-1] == sync and sync.mode == "replay" and sync.through == 72
    assert sync.revision == 6 and sync.view_id == subscription.after.view_id
    assert sync.view.clarification.question_id == str(wait)
    assert datetime.fromisoformat(sync.view.clarification.expires_at) == expires
    for frame in sent:
        text = encode_message(frame, sender="server")
        assert validate_message(text, sender="server") == frame
        assert frame.run_id == subscription.run_id and frame.sub_id == subscription.sub_id
        assert "allowed_actions" not in text and "preview" not in text
        if frame.type == "event":
            assert str(wait) not in text


@pytest.mark.parametrize(
    "status", ["completed", "partial_failed", "failed", "cancelled", "verification_pending"]
)
async def test_termination_does_not_invent_a_result_or_close_uncertain_work(subscription, status):
    terminal = status != "verification_pending"
    item = views.Position(seq=9, revision=6, kind="result" if terminal else "agent", status=status)
    source = Source(subscription, [item], status=status)
    event, sync = await recover(source, source.scope, subscription, **source.options)
    assert event.data.status == sync.view.status == status
    expected = {"status": status}
    if terminal:
        expected["result_status"] = "unavailable"
    assert (
        event.data.model_dump(exclude_unset=True)
        == sync.view.model_dump(exclude_unset=True)
        == expected
    )


@pytest.mark.parametrize("reason", ["gap", "unsupported", "too_many", "timeout", "first"])
async def test_fallback_never_sends_a_prefix_or_creates_a_legacy_wait(subscription, reason):
    events = [agent(9), agent(11 if reason == "gap" else 10)]
    if reason == "too_many":
        events = [agent(n) for n in range(9, 74)]
    source = Source(subscription, events, status="waiting_approval")
    if reason == "unsupported":
        source.options["supports"] = lambda f: f.type == "sync" or f.seq != 10
    elif reason == "timeout":
        source.options["deadline"] = monotonic()
    elif reason == "first":
        subscription.after = None
    transport = Transport()
    sync = await send_recovery(
        transport,
        source,
        source.scope,
        subscription,
        allowed=AsyncMock(return_value=True),
        **source.options,
    )
    transport.write.assert_awaited_once_with(sync)
    assert sync.mode == "snapshot" and sync.through == 0
    assert sync.view_id == str(source.snapshot.view_id)
    assert sync.view.model_dump(exclude_unset=True) == {"status": "waiting_approval"}


@pytest.mark.parametrize("reason", ["denied", "expired", "revoked", "closed", "timeout"])
async def test_stops_before_confirming_a_partial_replay(subscription, reason, monkeypatch):
    expires = datetime.now(UTC) + timedelta(minutes=-1 if reason == "expired" else 5)
    source = Source(
        subscription,
        [agent(9), agent(10)],
        status="waiting_approval",
        wait_id=uuid4(),
        expires_at=expires,
    )
    source.deny = reason == "denied"
    transport = Transport()
    allowed = AsyncMock(return_value=True)
    error = Rejected
    if reason == "revoked":
        allowed.side_effect = [True, False]
    elif reason == "closed":
        transport.write.side_effect = TransportClosed("closed")
        error = TransportClosed
    elif reason == "timeout":

        async def slow_send(frame):
            monkeypatch.setattr(
                "app.websocket_v1.recovery.monotonic", lambda: source.options["deadline"]
            )

        transport.write.side_effect = slow_send
        error = TimeoutError
    with pytest.raises(error):
        await send_recovery(
            transport, source, source.scope, subscription, allowed=allowed, **source.options
        )
    sent = [call.args[0] for call in transport.write.await_args_list]
    assert [frame.seq for frame in sent] == ([] if reason in {"denied", "expired"} else [9])


async def test_deadline_passed_after_runtime_selected_replay_blocks_first_write(
    subscription, monkeypatch
):
    source = Source(subscription, [agent(9)])
    transport = Transport()
    # Runtime 대역은 실제 단조 시계로 판정한다. 복구 모듈로 돌아올 때는 기한이 지났다.
    monkeypatch.setattr("app.websocket_v1.recovery.monotonic", lambda: source.options["deadline"])
    with pytest.raises(TimeoutError):
        await send_recovery(
            transport,
            source,
            source.scope,
            subscription,
            allowed=AsyncMock(return_value=True),
            **source.options,
        )
    transport.write.assert_not_called()


async def test_callbacks_cannot_change_the_size_checked_messages(subscription):
    source = Source(subscription, [agent(9)])
    transport = Transport()

    def supports(frame):
        if frame.type == "event":
            frame.data.message = "검사기에서 추가한 본문"
        return True

    async def allowed(sync):
        sync.view.message = "권한 확인 중 추가한 본문"
        return True

    await send_recovery(
        transport,
        source,
        source.scope,
        subscription,
        allowed=allowed,
        supports=supports,
        **source.options,
    )
    event, sync = [call.args[0] for call in transport.write.await_args_list]
    assert event.data.message is None and sync.view.message is None


@pytest.mark.parametrize(
    "changes", [{"run_id": str(UUID(int=1))}, {"view_id": "other"}, {"seq": 2**63}]
)
async def test_invalid_cursor_never_reaches_storage(subscription, changes):
    source = AsyncMock(spec=views.Views)
    subscription.after = subscription.after.model_copy(update=changes)
    with pytest.raises(InvalidMessage, match="invalid_cursor"):
        await recover(
            source,
            Scope(user_id=uuid4(), assistant_id=uuid4()),
            subscription,
            max_bytes=1024,
            deadline=monotonic() + 5,
        )
    source.recover.assert_not_called()
