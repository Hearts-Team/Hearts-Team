"""실제 Starlette 소켓 양쪽의 ASGI 입출력만 메모리로 대체한다."""

import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest
from starlette.websockets import WebSocket

from app.websocket_v1 import InvalidMessage, encode_message, validate_message
from app.websocket_v1.messages import Ack, Draining, Hello
from app.websocket_v1.transport import MessageTransport, TransportClosed, WebSocketTransport

pytestmark = pytest.mark.anyio
RUN = "10000000-0000-4000-8000-000000000001"
COMMAND = "20000000-0000-4000-8000-000000000002"
CANCEL = {
    "type": "command",
    "command_id": COMMAND,
    "run_id": RUN,
    "sub_id": "s1",
    "expected_revision": 1,
    "action": "cancel",
    "data": {},
}
ACK = Ack(type="ack", command_id=COMMAND, run_id=RUN, sub_id="s1", status="accepted")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
async def bound_socket_waits():
    async with asyncio.timeout(5):
        yield


class Peer:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.writes = []
        self.reading = asyncio.Event()
        self.writing = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.failure = None
        self.overlap = False

    async def connect(self, **options):
        socket = WebSocket({"type": "websocket"}, self.read, self.write)
        self.inbox.put_nowait({"type": "websocket.connect"})
        await socket.accept()
        self.reading.clear()
        return WebSocketTransport(socket, **options)

    def push(self, text):
        self.inbox.put_nowait({"type": "websocket.receive", "text": text})

    async def read(self):
        self.reading.set()
        frame = await self.inbox.get()
        if isinstance(frame, Exception):
            raise frame
        return frame

    async def write(self, frame):
        if frame["type"] == "websocket.accept":
            return
        self.overlap |= self.writing.is_set()
        self.writes.append(frame)
        self.writing.set()
        try:
            if frame["type"] == "websocket.send":
                await self.release.wait()
            if self.failure:
                raise self.failure
        finally:
            self.writing.clear()


async def test_receive_limit_changes_only_between_frames():
    peer = Peer()
    transport = await peer.connect(max_receive_bytes=16)
    peer.push(json.dumps(CANCEL))
    with pytest.raises(InvalidMessage, match="invalid_size"):
        await transport.receive()
    transport.set_receive_limit(1024)
    peer.reading.clear()
    pending = asyncio.create_task(transport.receive())
    await peer.reading.wait()
    with pytest.raises(ValueError):
        transport.set_receive_limit(16)
    peer.push(json.dumps(CANCEL))
    assert (await pending).command_id == COMMAND
    await transport.close()


async def test_receive_command_does_not_ack_or_consume_the_next_frame():
    peer = Peer()
    transport: MessageTransport = await peer.connect()
    peer.push(json.dumps(CANCEL))
    peer.push(json.dumps(CANCEL))
    command = await transport.receive()
    assert command.action == "cancel" and command.command_id == COMMAND
    assert peer.inbox.qsize() == 1
    assert await transport.receive() == command
    assert peer.writes == []

    await transport.send(ACK)
    assert peer.writes == [{"type": "websocket.send", "text": encode_message(ACK, sender="server")}]
    await transport.close()


async def test_published_examples_use_one_text_message_per_step():
    path = Path(__file__).resolve().parents[1] / "examples/websocket-v1/websocket-v1.examples.json"
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    counts = Counter()
    kinds = set()
    for case in cases:
        peer = Peer()
        transport = await peer.connect()
        for step in case["steps"]:
            sender = step["from"]
            counts[sender] += 1
            if sender == "scenario":
                continue
            expected = step["message"]
            text = json.dumps(expected, ensure_ascii=False)
            if sender == "app":
                peer.push(text)
                model = await transport.receive()
                actual = model.model_dump(mode="json", exclude_unset=True)
                assert peer.writes == []
            else:
                await transport.send(validate_message(text, sender="server"))
                (frame,) = peer.writes
                assert frame["type"] == "websocket.send" and "bytes" not in frame
                actual = json.loads(frame["text"])
                peer.writes.clear()
            assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
            kinds.add(actual["type"])
        await transport.close()
    assert len(cases) == 63 and len(kinds) == 32
    assert counts == {"app": 217, "server": 284, "scenario": 142}


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"bytes": b"PRIVATE"}, "expected_text"),
        ({"bytes": b"", "text": json.dumps(CANCEL)}, "expected_text"),
        ({"text": '{"type":"PRIVATE"'}, "invalid_json"),
        ({"text": '{"type":"command","type":"PRIVATE"}'}, "invalid_json"),
        ({"text": encode_message(ACK, sender="server")}, "invalid_message"),
        ({"text": json.dumps(dict(CANCEL, data={"reason": "PRIVATE"}))}, "invalid_message"),
    ],
)
async def test_bad_input_is_not_dispatched_or_echoed(payload, reason):
    peer = Peer()
    transport = await peer.connect()
    peer.inbox.put_nowait({"type": "websocket.receive", **payload})
    with pytest.raises(InvalidMessage, match=f"^{reason}$") as error:
        await transport.receive()
    assert error.value.__context__ is None
    peer.push(json.dumps(CANCEL))
    assert (await transport.receive()).command_id == COMMAND
    assert not peer.writes
    await transport.close()


async def test_send_revalidates_before_writing():
    peer = Peer()
    transport = await peer.connect()
    bad = Hello(type="hello", connection_id="c", features=[], limits={"a": 1})
    bad.limits["a"] = False
    for message in (bad, validate_message(json.dumps(CANCEL), sender="app"), CANCEL):
        with pytest.raises(InvalidMessage):
            await transport.send(message)
    assert not peer.writes
    await transport.close()


async def test_queued_send_rechecks_access_after_the_preceding_write():
    peer = Peer()
    transport = await peer.connect()
    peer.release.clear()
    first = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    permitted = True

    async def check():
        if not permitted:
            raise PermissionError

    queued = asyncio.create_task(transport.send(ACK, before_write=check))
    await asyncio.sleep(0)
    permitted = False
    peer.release.set()
    await first
    with pytest.raises(PermissionError):
        await queued
    assert peer.writes == [{"type": "websocket.send", "text": encode_message(ACK, sender="server")}]
    await transport.close()


async def test_check_absorbing_cancellation_cannot_allow_a_late_write():
    peer = Peer()
    transport = await peer.connect(write_timeout=0.02)
    cancelled = asyncio.Event()

    async def late_check():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()

    with pytest.raises(TimeoutError):
        await transport.send(ACK, before_write=late_check)
    await cancelled.wait()
    assert not peer.writes
    await transport.send(ACK)
    assert len(peer.writes) == 1
    await transport.close()


async def test_slow_send_allows_reads_but_serializes_writes():
    peer = Peer()
    transport = await peer.connect()
    peer.release.clear()
    first = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    notice = Draining(type="draining", retry_after_ms=123)
    second = asyncio.create_task(transport.send(notice))
    peer.push(json.dumps(CANCEL))
    assert (await transport.receive()).action == "cancel"
    assert not second.done() and len(peer.writes) == 1
    peer.release.set()
    await asyncio.gather(first, second)
    assert [json.loads(frame["text"])["type"] for frame in peer.writes] == ["ack", "draining"]
    assert not peer.overlap
    await transport.close()


async def test_close_stops_pending_reads_and_writes_only_once():
    peer = Peer()
    transport = await peer.connect()
    peer.release.clear()
    reader = asyncio.create_task(transport.receive())
    await peer.reading.wait()
    with pytest.raises(RuntimeError, match="receive_in_progress"):
        await transport.receive()
    first = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    queued = asyncio.create_task(transport.send(ACK))
    await asyncio.gather(transport.close(), transport.close())
    for task in (reader, first, queued):
        with pytest.raises(TransportClosed):
            await task
    await transport.close()
    with pytest.raises(TransportClosed):
        await transport.receive()
    with pytest.raises(TransportClosed):
        await transport.send(ACK)
    assert transport.closed and not peer.overlap
    assert [frame["type"] for frame in peer.writes] == ["websocket.send", "websocket.close"]


@pytest.mark.parametrize("failure", [OSError("PRIVATE"), RuntimeError("PRIVATE"), None])
async def test_disconnect_ends_only_this_connection(failure):
    peer = Peer()
    transport = await peer.connect()
    peer.inbox.put_nowait(
        failure or {"type": "websocket.disconnect", "code": 1001, "reason": "PRIVATE"}
    )
    with pytest.raises(TransportClosed) as error:
        await transport.receive()
    assert error.value.__context__ is None and "PRIVATE" not in str(error.value)
    assert transport.closed
    with pytest.raises(TransportClosed):
        await transport.send(ACK)
    await transport.close()
    assert not any(frame["type"] == "websocket.send" for frame in peer.writes)
    other = Peer()
    replacement = await other.connect()
    peer.push(json.dumps(CANCEL))
    other.push(json.dumps(dict(CANCEL, sub_id="s2")))
    assert (await replacement.receive()).sub_id == "s2"
    assert other.writes == []
    await replacement.close()


async def test_failed_write_never_retries_or_drains_queued_messages():
    peer = Peer()
    peer.release.clear()
    peer.failure = OSError("PRIVATE")
    transport = await peer.connect()
    first = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    queued = asyncio.create_task(transport.send(ACK))
    peer.release.set()
    for task in (first, queued):
        with pytest.raises(TransportClosed) as error:
            await task
        assert error.value.__context__ is None and "PRIVATE" not in str(error.value)
    assert transport.closed and len(peer.writes) == 1
    await transport.close()


async def test_cancelled_waiter_releases_bytes_but_interrupted_write_closes():
    peer = Peer()
    size = len(encode_message(ACK, sender="server").encode())
    transport = await peer.connect(max_pending_bytes=2 * size)
    peer.release.clear()
    first = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    queued = asyncio.create_task(transport.send(ACK))
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    replacement = asyncio.create_task(transport.send(ACK))
    await asyncio.sleep(0)
    assert not transport.closed and not replacement.done()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(TransportClosed):
        await replacement
    await transport.close()
    assert [frame["type"] for frame in peer.writes] == ["websocket.send", "websocket.close"]


async def test_utf8_budget_counts_writing_and_waiting_messages():
    peer = Peer()
    hello = Hello(type="hello", connection_id="연결", features=[], limits={})
    size = len(encode_message(hello, sender="server").encode("utf-8"))
    transport = await peer.connect(max_pending_bytes=2 * size - 1)
    peer.release.clear()
    first = asyncio.create_task(transport.send(hello))
    await peer.writing.wait()
    with pytest.raises(TransportClosed, match="send_limit_exceeded"):
        await transport.send(hello)
    with pytest.raises(TransportClosed):
        await first
    await transport.close()
    assert len(peer.writes) == 2 and peer.writes[-1]["code"] == 1013


async def test_stalled_write_times_out_without_retransmission():
    peer = Peer()
    peer.release.clear()
    transport = await peer.connect(write_timeout=0.02)
    with pytest.raises(TransportClosed, match="write_timeout"):
        await transport.send(ACK)
    await transport.close()
    assert transport.closed and not peer.overlap
    assert [frame["type"] for frame in peer.writes] == ["websocket.send", "websocket.close"]


async def test_close_failure_is_reported_without_repeating_or_leaking_it():
    peer = Peer()
    transport = await peer.connect()
    peer.failure = RuntimeError("PRIVATE")
    for _ in range(2):
        with pytest.raises(TransportClosed, match="^close_failed$") as error:
            await transport.close()
        assert error.value.__context__ is None
    assert transport.closed and len(peer.writes) == 1


async def test_driver_cannot_turn_a_timeout_into_a_success():
    class LatePeer(Peer):
        async def write(self, frame):
            try:
                await super().write(frame)
            except asyncio.CancelledError:
                # 입출력 구현이 취소를 흡수하고 정상 반환해도 시간 초과가 우선한다.
                return

    peer = LatePeer()
    peer.release.clear()
    transport = await peer.connect(write_timeout=0.02)
    with pytest.raises(TransportClosed, match="write_timeout"):
        await transport.send(ACK)
    await transport.close()
    assert transport.closed and not peer.overlap
    assert [frame["type"] for frame in peer.writes] == ["websocket.send", "websocket.close"]


async def test_peer_disconnect_interrupts_a_blocked_write_without_a_second_close():
    peer = Peer()
    transport = await peer.connect()
    peer.release.clear()
    sending = asyncio.create_task(transport.send(ACK))
    await peer.writing.wait()
    peer.inbox.put_nowait({"type": "websocket.disconnect", "code": 1001})
    with pytest.raises(TransportClosed, match="peer_disconnected"):
        await transport.receive()
    with pytest.raises(TransportClosed):
        await sending
    await transport.close()
    assert transport.closed and len(peer.writes) == 1


async def test_cancelling_one_close_waiter_does_not_cancel_shutdown():
    class SlowClosePeer(Peer):
        async def write(self, frame):
            await super().write(frame)
            if frame["type"] == "websocket.close":
                started.set()
                await self.release.wait()

    started = asyncio.Event()
    peer = SlowClosePeer()
    transport = await peer.connect()
    peer.release.clear()
    closing = asyncio.create_task(transport.close())
    await started.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert transport.closed
    peer.release.set()
    await transport.close()
    assert len(peer.writes) == 1 and peer.writes[0]["type"] == "websocket.close"


@pytest.mark.parametrize("peer_gone", [True, False])
async def test_late_reader_cannot_block_disconnect_or_shutdown(peer_gone):
    class LateReader(Peer):
        async def read(self):
            try:
                return await super().read()
            except asyncio.CancelledError:
                interrupted.set()
                await allow_late_read.wait()
                return {"type": "websocket.receive", "text": json.dumps(CANCEL)}

    peer = LateReader()
    interrupted = asyncio.Event()
    allow_late_read = asyncio.Event()
    transport = await peer.connect()
    reader = asyncio.create_task(transport.receive())
    await peer.reading.wait()
    try:
        if peer_gone:
            peer.failure = OSError("PRIVATE")
            with pytest.raises(TransportClosed):
                await transport.send(ACK)
        await transport.close()
        await interrupted.wait()
        with pytest.raises(TransportClosed):
            await reader
        assert transport.closed and len(peer.writes) == 1
        assert peer.writes[0]["type"] == ("websocket.send" if peer_gone else "websocket.close")
    finally:
        allow_late_read.set()


async def test_stalled_close_times_out_for_all_callers_even_if_driver_ignores_cancel():
    class StuckClosePeer(Peer):
        async def write(self, frame):
            await super().write(frame)
            if frame["type"] == "websocket.close":
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    interrupted.set()
                    await self.release.wait()

    peer = StuckClosePeer()
    interrupted = asyncio.Event()
    peer.release.clear()
    transport = await peer.connect(write_timeout=0.02)
    try:
        results = await asyncio.gather(transport.close(), transport.close(), return_exceptions=True)
        await interrupted.wait()
        assert all(
            isinstance(error, TransportClosed) and str(error) == "close_failed" for error in results
        )
        assert transport.closed and len(peer.writes) == 1
    finally:
        peer.release.set()
