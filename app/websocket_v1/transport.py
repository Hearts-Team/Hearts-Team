"""인증과 연결 수락을 마친 서버 소켓 하나에 대응하는 hearts.v1 입출력."""

import asyncio
import math
from collections.abc import Callable, Coroutine
from typing import Any, Protocol, cast

from starlette.websockets import WebSocket, WebSocketDisconnect

from . import InvalidMessage, encode_message, validate_message
from .common import Record
from .messages import AppMessage, ServerMessage

type BeforeWrite = Callable[[], Coroutine[Any, Any, None]]


class TransportClosed(ConnectionError):
    """이 연결로는 더 이상 송수신할 수 없다. 전송 중이던 메시지의 전달 여부는 모른다."""


class MessageTransport(Protocol):
    """업무 처리부에는 원시 소켓 대신 이 세 연산만 전달한다."""

    async def receive(self) -> AppMessage: ...
    async def send(
        self, message: ServerMessage, *, before_write: BeforeWrite | None = None
    ) -> None: ...
    async def close(self) -> None: ...


def _cancel_io(task: asyncio.Task) -> None:
    # 취소 이후 뒤늦게 도착하는 하위 예외도 원문이 이벤트 루프 로그에 남지 않게 회수한다.
    task.cancel()
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())


class WebSocketTransport:
    """연결별로 한 곳에서 읽고, 여러 송신 요청은 한 번에 하나씩 쓴다."""

    def __init__(
        self,
        socket: WebSocket,
        *,
        max_pending_bytes: int = 1 << 20,
        write_timeout: float = 10.0,
        max_receive_bytes: int = 1 << 20,
    ) -> None:
        if type(max_pending_bytes) is not int or max_pending_bytes <= 0:
            raise ValueError("invalid_transport_limits")
        if not math.isfinite(write_timeout) or write_timeout <= 0:
            raise ValueError("invalid_transport_limits")
        if type(max_receive_bytes) is not int or max_receive_bytes <= 0:
            raise ValueError("invalid_transport_limits")
        self._max_receive_bytes = max_receive_bytes
        self._socket = socket
        self._max_pending_bytes = max_pending_bytes
        self._write_timeout = write_timeout
        self._pending_bytes = 0
        self._write_lock = asyncio.Lock()
        self._reading = False
        self._active: dict[asyncio.Task, asyncio.Future] = {}
        self._writer: asyncio.Task | None = None
        self._closed = False
        self._closing: asyncio.Task[bool] | None = None

    def set_receive_limit(self, size: int) -> None:
        """기능 협상을 마치고 다음 수신 전에만 크기 상한을 바꾼다."""
        if self._reading or type(size) is not int or size <= 0:
            raise ValueError("invalid_transport_limits")
        self._max_receive_bytes = size

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_open(self) -> None:
        if self._closed:
            raise TransportClosed("transport_closed")

    async def receive(self) -> AppMessage:
        """앱이 보낸 텍스트 한 건만 읽는다. 명령 접수나 ACK 생성은 하지 않는다."""
        self._ensure_open()
        if self._reading:
            raise RuntimeError("receive_in_progress")
        self._reading = True
        try:
            frame = await self._io(self._socket.receive())
        finally:
            self._reading = False

        if frame.get("type") == "websocket.disconnect":
            self._stop(peer_gone=True)
            raise TransportClosed("peer_disconnected")
        if frame.get("type") != "websocket.receive" or frame.get("bytes") is not None:
            raise InvalidMessage("expected_text")
        text = frame.get("text")
        if not isinstance(text, str):
            raise InvalidMessage("expected_text")
        if len(text) > self._max_receive_bytes:
            raise InvalidMessage("invalid_size")
        if len(text.encode("utf-8")) > self._max_receive_bytes:
            raise InvalidMessage("invalid_size")
        return cast(AppMessage, validate_message(text, sender="app"))

    async def send(
        self, message: ServerMessage, *, before_write: BeforeWrite | None = None
    ) -> None:
        """대기 전에 형식을 검증하고 전송할 텍스트를 고정한다. 재시도하지 않는다."""
        self._ensure_open()
        if not isinstance(message, Record):
            raise InvalidMessage("invalid_message")
        text = encode_message(message, sender="server")
        size = len(text.encode("utf-8"))
        if self._pending_bytes + size > self._max_pending_bytes:
            self._stop(code=1013)
            raise TransportClosed("send_limit_exceeded")

        self._pending_bytes += size
        try:
            async with self._write_lock:
                self._ensure_open()
                if before_write is not None:
                    # 앞선 쓰기가 끝날 때까지 기다리는 사이에 공개 자격이 바뀔 수 있다.
                    await self._check_write(before_write)
                    self._ensure_open()
                try:
                    async with asyncio.timeout(self._write_timeout):
                        await self._io(self._socket.send_text(text), writing=True)
                except TimeoutError:
                    pass
                else:
                    return
                raise TransportClosed("write_timeout")
        finally:
            self._pending_bytes -= size

    async def _check_write(self, check: BeforeWrite) -> None:
        # 검사 쪽에서 취소를 흡수해도 이미 만료된 송신을 허용하지 않는다.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._write_timeout
        task = asyncio.create_task(check())
        waiter = asyncio.shield(task)
        self._active[task] = waiter
        try:
            async with asyncio.timeout_at(deadline):
                await waiter
            if loop.time() >= deadline:
                raise TimeoutError
        except asyncio.CancelledError:
            self._ensure_open()
            raise
        finally:
            del self._active[task]
            if not task.done():
                _cancel_io(task)

    async def _io[T](self, operation: Coroutine[Any, Any, T], *, writing: bool = False) -> T:
        # 소켓이 취소 요청을 무시해도 호출자의 대기와 시간 제한은 독립적으로 끝낸다.
        task = asyncio.create_task(operation)
        waiter = asyncio.shield(task)
        self._active[task] = waiter
        if writing:
            self._writer = task
        try:
            result = await waiter
        except asyncio.CancelledError:
            self._stop(code=1011)
            caller = asyncio.current_task()
            if caller and caller.cancelling():
                raise
        except (WebSocketDisconnect, OSError):
            self._stop(peer_gone=True)
        except Exception:
            # 하위 연결의 예외에는 메시지 본문이나 원격 종료 사유가 들어갈 수 있다.
            self._stop(code=1011)
        else:
            self._ensure_open()
            return result
        finally:
            del self._active[task]
            if writing:
                self._writer = None
        raise TransportClosed("transport_closed")

    def _stop(self, *, peer_gone: bool = False, code: int = 1000) -> None:
        if self._closed:
            return
        self._closed = True
        for task, waiter in self._active.items():
            waiter.cancel()
            _cancel_io(task)
        if not peer_gone:
            self._closing = asyncio.create_task(self._finish_close(self._writer, code))

    async def _finish_close(self, writer: asyncio.Task | None, code: int) -> bool:
        # 수신 대기는 종료를 막지 않는다. 쓰기가 끝나야 다음 프레임을 쓸 수 있다.
        closing = None
        try:
            async with asyncio.timeout(self._write_timeout):
                if writer is not None:
                    await asyncio.wait([writer])
                closing = asyncio.create_task(self._socket.close(code=code))
                await asyncio.wait([closing])
        except TimeoutError:
            if closing is not None:
                _cancel_io(closing)
            return False
        return not closing.cancelled() and closing.exception() is None

    async def close(self) -> None:
        """종료를 한 번만 요청한다. 중복 호출도 같은 종료가 끝날 때까지 기다린다."""
        self._stop()
        if self._closing is not None and not await asyncio.shield(self._closing):
            raise TransportClosed("close_failed")
