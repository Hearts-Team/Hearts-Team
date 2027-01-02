"""공용 API의 연결 수명만 담당한다. 인증·명령·구독은 원 실행부에서 한 번 처리한다."""

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from ipaddress import IPv4Address

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse, StreamingResponse
from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from app.websocket_v1 import PROTOCOL

from .cluster import Owner, SocketHeaders, runtime_dir

_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=10)

_HOP = {
    b"connection",
    b"upgrade",
    b"proxy-connection",
    b"keep-alive",
    b"te",
    b"transfer-encoding",
    b"trailer",
    b"proxy-authenticate",
    b"proxy-authorization",
}


def _headers(raw):
    # 중복 헤더의 순서와 개수를 유지한다. 인증·키·쿠키는 연결 간에 공유하지 않는다.
    return [(k.lower(), v) for k, v in raw if k.lower() not in _HOP]


class _Stream(StreamingResponse):
    def __init__(self, reply):
        self.reply = reply
        super().__init__(reply.aiter_raw(), status_code=reply.status_code)
        self.raw_headers = _headers(reply.headers.raw)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.reply.aclose()


async def _bridge(socket, upstream):
    async def receive():
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                return
            await upstream.send(
                message["text"] if message.get("text") is not None else message["bytes"]
            )

    async def send():
        async for message in upstream:
            if isinstance(message, str):
                await socket.send_text(message)
            else:
                await socket.send_bytes(message)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = group.create_task(receive()), group.create_task(send())
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
    except* (ConnectionClosed, WebSocketDisconnect, OSError):
        pass
    code = upstream.close_code
    if code not in (None, 1005, 1006, 1015):
        return code
    return 1013


def create_frontend():
    path = str(runtime_dir() / "owner.sock")
    host = str(IPv4Address(os.getenv("PLAYGROUND_HOST", "")))

    @asynccontextmanager
    async def lifespan(app):
        # 쿠키 저장소가 있는 Client를 사용하지 않는다. 연결 실패나 응답 유실 시 재전송하지 않는다.
        async with (
            httpx.AsyncHTTPTransport(uds=path, retries=0, limits=_LIMITS) as transport,
            httpx.AsyncHTTPTransport(uds=path, retries=0, limits=_LIMITS) as events,
        ):
            async with asyncio.timeout(6):
                reply = await transport.handle_async_request(
                    httpx.Request("GET", "http://owner/health")
                )
                try:
                    if (
                        reply.status_code != 200
                        or reply.headers.get("x-hearts-runtime") != Owner.version
                    ):
                        raise RuntimeError("동일 버전의 원 실행부를 먼저 준비하세요.")
                finally:
                    await reply.aclose()
            yield {"transport": transport, "events": events}

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SocketHeaders)

    @app.api_route(
        "/{path:path}", methods=["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"]
    )
    async def forward(request: Request):
        raw = request.scope["raw_path"]
        if query := request.scope["query_string"]:
            raw += b"?" + query
        try:
            url = httpx.URL("http://owner", raw_path=raw)
            if url.raw_path != raw or len(request.headers.getlist("host")) != 1:
                return JSONResponse({}, status_code=400)
            # SSE와 첫 대화의 NDJSON이 답변·승인·취소용 연결을 점유하지 않게 한다.
            route = request.scope["path"]
            stream = (request.method == "GET" and route.endswith("/events")) or (
                request.method == "POST"
                and route.startswith("/api/runs/match/")
                and route.endswith(("/voice", "/messages"))
            )
            transport = request.state.events if stream else request.state.transport
            timeout = {"pool": 3.0, "connect": 5.0}
            if route == "/health":
                timeout["read"] = 5.0
            outgoing = httpx.Request(
                request.method,
                url,
                headers=_headers(request.headers.raw),
                content=request.stream(),
                extensions={"timeout": timeout},
            )
            return _Stream(await transport.handle_async_request(outgoing))
        except (httpx.InvalidURL, UnicodeError, httpx.LocalProtocolError):
            return JSONResponse({}, status_code=400)
        except (httpx.TransportError, OSError):
            return JSONResponse({}, status_code=503, headers={"Cache-Control": "no-store"})

    @app.websocket("/{path:path}")
    async def watch(socket: WebSocket):
        route = socket.scope["path"]
        if (
            route not in {"/runs/ws", "/api/runs/ws"}
            or socket.scope["query_string"]
            or socket.scope["subprotocols"] != [PROTOCOL]
            or socket.headers.getlist("host") != [host]
        ):
            return await socket.close(code=1008)
        headers = [
            (k.decode("ascii"), v.decode("latin-1"))
            for k, v in _headers(socket.headers.raw)
            if k != b"host" and not k.startswith(b"sec-websocket-")
        ]
        try:
            async with unix_connect(
                path,
                uri=f"ws://{host}{route}",
                proxy=None,
                compression=None,
                subprotocols=[PROTOCOL],
                additional_headers=headers,
                open_timeout=5,
                close_timeout=1,
            ) as upstream:
                if upstream.subprotocol != PROTOCOL:
                    return await socket.close(code=1008)
                await socket.accept(subprotocol=PROTOCOL)
                code = await _bridge(socket, upstream)
        except InvalidHandshake:
            code = 1008
        except (OSError, TimeoutError, ConnectionClosed, WebSocketDisconnect):
            code = 1013
        with suppress(WebSocketDisconnect, OSError):
            await socket.close(code=code)

    return app
