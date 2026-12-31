"""Conversation-only Android trial. No Run, memory, tools or Responses delegation."""

import asyncio
import json
import logging
import math
import re
import sqlite3
from contextlib import aclosing
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import UUID

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from openai import APIStatusError, AsyncOpenAI, OpenAIError
from openai.resources.live.sideband import AsyncSidebandConnection
from pydantic import Field, StrictBool, ValidationError
from websockets.exceptions import WebSocketException

from app.contracts._base import Contract
from app.core.budget import KST
from app.core.config import openai_api_key

from .live_speech import SpeechGate
from .live_time import MINIMUM_SECONDS, LiveTime

PATH = "/api/live-voice"
LIMIT = 64 * 1024
INSTRUCTIONS = (
    "당신은 AI 음성 비서 아이리스입니다. 한국어 존댓말로 짧고 자연스럽게 대화하세요. "
    "이번 시험은 음성 대화만 됩니다. 검색, 재생, 기기 조작, 저장, 전송 등 외부 작업은 "
    "시작하거나 수행할 수 없습니다. 작업을 요청하면 '지금은 대화만 가능해요.'라고 답하세요. "
    "작업을 했거나 하고 있다고 말하지 마세요. 비밀이나 개인정보를 요구하지 마세요."
)
UNAVAILABLE = "외부 작업을 할 수 없습니다. '지금은 대화만 가능해요.'라고 답하세요."
LOST_CLIENT_SECONDS = 45
CONNECTION_ERRORS = (TimeoutError, OSError, OpenAIError, WebSocketException, ValueError)


class Offer(Contract):
    request_id: UUID
    consent: StrictBool
    sdp: str = Field(min_length=1, max_length=LIMIT)


def _line(**event) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


async def _receive(socket: AsyncSidebandConnection, timeout: float) -> dict:
    try:
        async with asyncio.timeout(timeout):
            event = json.loads(await socket.recv_bytes())
    except TimeoutError:
        return {}  # Feed the segment timer even when the provider sends no frames.
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise ValueError("invalid event")
    return event


class Conversation:
    def __init__(self, deadline: float):
        self.deadline = deadline
        self.seconds: int | None = None
        self.closed = False
        self.input_parts = self.output_parts = self.audio_chunks = 0
        self.released = self.blocked = 0

    def _closed(self, event: dict) -> bool:
        if event.get("type") != "session.closed":
            return False
        self.closed = True
        usage = event.get("usage")
        seconds = usage.get("seconds") if isinstance(usage, dict) else None
        if type(seconds) in (int, float) and 0 <= seconds < 86400:
            self.seconds = max(MINIMUM_SECONDS, math.ceil(seconds))
        return True

    async def _close(self, socket: AsyncSidebandConnection) -> None:
        # Android may have closed its HTTP stream first. Do not refund an unknown bill.
        if self.closed:
            return
        with anyio.move_on_after(2, shield=True):
            await socket.session.close()
            while not self._closed(await _receive(socket, 2)):
                pass

    async def _listen(self, socket: AsyncSidebandConnection):
        gate = SpeechGate()
        started = False
        now = monotonic()
        ping = now + 5
        expires = now + 15
        phrase = ""
        last_word = 0.0
        while True:
            event = await _receive(socket, 0.1)
            now = monotonic()
            kind = event.get("type")
            if self._closed(event):
                reason = "closed" if event.get("reason") == "remote_hangup" else "error"
                yield _line(type="end", reason=reason)
                return
            if now >= self.deadline:
                yield _line(type="end", reason="budget")
                return
            if kind == "error" or now >= expires:
                yield _line(type="end", reason="error")
                return
            if now >= ping:
                yield _line(type="ping")
                ping = now + 5
            if kind == "session.started" and not started:
                started = True
                # Android measures actual speech and playback. This backstop limits lost clients.
                expires = now + LOST_CLIENT_SECONDS
                yield _line(type="ready")
            if not started:
                continue
            if kind == "session.output_audio.delta":
                self.audio_chunks += 1
            elif kind == "session.output_transcript.delta":
                self.output_parts += 1
            if kind == "session.input_transcript.delta":
                text = event.get("delta")
                if not isinstance(text, str) or not text:
                    continue
                if now - last_word > 0.8:
                    phrase = ""
                phrase = (phrase + text)[-128:]
                last_word = now
                if text.strip():
                    self.input_parts += 1
                    gate.interrupt()
                    expires = now + LOST_CLIENT_SECONDS
                yield _line(type="user", text=text)
            if now - last_word >= 0.8 and phrase.strip(" \n.!?。") == "그만":
                yield _line(type="end", reason="stop")
                return
            if kind == "session.delegation.created":
                delegation = event.get("delegation")
                if not isinstance(delegation, dict) or not isinstance(delegation.get("id"), str):
                    raise ValueError("missing client delegation")
                await socket.session.commentary.append(
                    delegation_id=delegation["id"], content=UNAVAILABLE
                )
            for chunk in gate.feed(event, now):
                if chunk["type"] == "speech":
                    self.released += 1
                    expires = now + LOST_CLIENT_SECONDS
                else:
                    self.blocked += 1
                    await socket.session.instructions.append(
                        delegation_id=None, content=UNAVAILABLE
                    )
                yield _line(**chunk)

    async def run(self, offer: Offer):
        async with AsyncOpenAI(
            api_key=openai_api_key(),
            base_url="https://api.openai.com/v1",
            max_retries=0,
            timeout=10,
        ) as client:
            try:
                result = await client.live.create(
                    session={
                        "model": "gpt-live-1.2",
                        "store": False,
                        "instructions": INSTRUCTIONS,
                        "audio": {"output": {"voice": "noeul"}},
                        "delegation": {"type": "client"},
                    },
                    transport={"type": "webrtc", "sdp": offer.sdp},
                )
            except APIStatusError as exc:
                if 400 <= exc.status_code < 500:
                    self.seconds = 0
                raise
            # Never release the SDP answer before the server can police playback.
            async with client.live.sideband.connect(
                session_id=result.session.id,
                max_retries=0,
                websocket_connection_options={
                    "open_timeout": 5,
                    "close_timeout": 1,
                    "max_size": 1024 * 1024,
                },
            ) as socket:
                try:
                    yield _line(type="answer", sdp=result.transport.sdp)
                    async for line in self._listen(socket):
                        yield line
                finally:
                    await self._close(socket)


class _TrialStream(StreamingResponse):
    # Include HTTP backpressure in the limit. Close on cancellation even at an ASGI send.
    def __init__(self, offer: Offer, clock: LiveTime, duration: int):
        self.clock = clock
        self.call = Conversation(monotonic() + duration)
        super().__init__(self.call.run(offer), media_type="application/x-ndjson")

    async def stream_response(self, send):
        try:
            async with aclosing(self.body_iterator), asyncio.timeout_at(self.call.deadline + 1):
                await super().stream_response(send)
        except CONNECTION_ERRORS:
            await send({"type": "http.response.body", "body": _line(type="end", reason="error")})
        finally:
            logging.getLogger("uvicorn.error").warning(
                "live_trial input_parts=%d output_parts=%d audio_chunks=%d released=%d blocked=%d",
                self.call.input_parts,
                self.call.output_parts,
                self.call.audio_chunks,
                self.call.released,
                self.call.blocked,
            )
            if self.call.seconds is not None:
                with anyio.CancelScope(shield=True):
                    await asyncio.to_thread(self.clock.finish, self.call.seconds)


def install(app: FastAPI, directory: Path) -> None:
    """Only the explicitly enabled, loopback phone lab registers this route."""

    @app.post(PATH, include_in_schema=False)
    async def connect(request: Request):
        if not getattr(request.state, "mobile_api", False):
            raise HTTPException(403, "시험용 앱 인증이 필요해요.")
        length = request.headers.get("content-length", "")
        if not length.isdecimal() or len(length) > 5 or int(length) > LIMIT:
            raise HTTPException(413, "연결 요청 크기를 확인하세요.")
        try:
            offer = Offer.model_validate_json(await request.body())
        except ValidationError:
            raise HTTPException(422, "연결 요청을 확인하세요.") from None
        if not offer.consent:
            raise HTTPException(403, "음성 전송에 동의해야 대화할 수 있어요.")
        media = re.findall(r"^m=(\S+)", offer.sdp, flags=re.MULTILINE)
        if (
            not offer.sdp.startswith("v=0")
            or media.count("audio") != 1
            or set(media) - {"audio", "application"}
        ):
            raise HTTPException(422, "음성 연결만 사용할 수 있어요.")
        clock = LiveTime(
            directory / "live-voice.sqlite", request.state.scope.user_id, offer.request_id
        )
        try:
            duration = await asyncio.to_thread(clock.reserve, datetime.now(KST))
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "사용 시간을 확인할 수 없어요.") from None
        return _TrialStream(offer, clock, duration)
