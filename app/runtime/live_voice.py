"""Mobile WebRTC conversations. No Run, memory, tools or Responses delegation."""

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
from typing import Literal
from uuid import UUID

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from openai import APIStatusError, AsyncOpenAI, OpenAIError
from openai.resources.live.sideband import AsyncSidebandConnection
from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from pydantic import Field, StrictBool, ValidationError
from websockets.exceptions import WebSocketException

from app.contracts._base import Contract
from app.core.budget import KST
from app.core.config import openai_api_key

from .live_time import MINIMUM_SECONDS, LiveTime, SharedLiveTime

PATH = "/api/live-voice"
LIMIT = 64 * 1024
INSTRUCTIONS = (
    "당신은 AI 음성 비서 아이리스입니다. 한국어 존댓말로 짧고 자연스럽게 대화하세요. "
    "일상 대화와 질문에는 직접 답하고, 사용자가 끼어들면 듣고 새 말에 맞춰 답하세요. "
    "비밀이나 개인정보를 요구하지 마세요. 이번 연결은 대화 전용입니다. "
    "사용자가 실제 검색, 재생, 기기 조작, 저장, 전송 등 외부 작업을 요청하면 "
    "Hearts에 위임해 실행 여부를 확인하세요. 기다리는 동안 대화를 이어가되 "
    "사용자의 말이나 자신의 답변을 작업의 접수, 진행, 완료 근거로 삼지 마세요. "
    "Hearts의 결과가 앞서 한 말과 다르면 사용자가 다시 묻기 전에 잘못 말한 부분을 "
    "바로 정정하고 실제 상태를 알려 주세요. 이미 정확히 안내한 내용은 반복하지 마세요."
)
NOT_EXECUTED = "Hearts 확인 결과: 실시간 음성 대화에서는 요청한 외부 작업을 시작하지 않았습니다. 일반 채팅에서 요청해 주세요."
LOST_CLIENT_SECONDS = 45
CONNECTION_ERRORS = (TimeoutError, OSError, OpenAIError, WebSocketException, ValueError)


# Iris names are separate from the API's Korean voice IDs. Retain the old wire values.
Voice = Literal["noeul", "sandeul"]
Speaker = Literal["haetsal", "hanul", "noeul", "sandeul"]
VOICES: dict[Speaker, Voice] = {
    "haetsal": "noeul",
    "hanul": "sandeul",
    "noeul": "noeul",
    "sandeul": "sandeul",
}


class Offer(Contract):
    request_id: UUID
    consent: StrictBool
    sdp: str = Field(min_length=1, max_length=LIMIT)
    voice: Speaker = "noeul"


def _line(**event) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


async def _receive(socket: AsyncSidebandConnection, timeout: float) -> dict:
    try:
        async with asyncio.timeout(timeout):
            event = json.loads(await socket.recv_bytes())
    except TimeoutError:
        return {}  # Check stop, keepalive and deadlines even during silence.
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise ValueError("invalid event")
    return event


class Conversation:
    def __init__(self, deadline: float):
        self.deadline = deadline
        self.seconds: int | None = None
        self.closed = False
        self.input_parts = self.output_parts = self.feedback_sent = 0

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
        # The phone may have closed its HTTP stream first. Do not refund an unknown bill.
        if self.closed:
            return
        with anyio.move_on_after(2, shield=True):
            await socket.session.close()
            while not self._closed(await _receive(socket, 2)):
                pass

    async def _listen(self, socket: AsyncSidebandConnection):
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
                # The phone measures actual speech and playback. This backstop limits lost clients.
                expires = now + LOST_CLIENT_SECONDS
                yield _line(type="ready")
            if not started:
                continue
            # Only captions travel over HTTP. They may precede or lag WebRTC audio.
            text = event.get("delta")
            if isinstance(text, str) and text:
                if kind == "session.input_transcript.delta":
                    if now - last_word > 0.8:
                        phrase = ""
                    phrase = (phrase + text)[-128:]
                    last_word = now
                    if text.strip():
                        self.input_parts += 1
                        expires = now + LOST_CLIENT_SECONDS
                    yield _line(type="user", text=text)
                elif kind == "session.output_transcript.delta":
                    self.output_parts += 1
                    if text.strip():
                        expires = now + LOST_CLIENT_SECONDS
                    yield _line(type="assistant", text=text)
            if now - last_word >= 0.8 and phrase.strip(" \n.!?。") == "그만":
                yield _line(type="end", reason="stop")
                return
            if kind == "session.delegation.created":
                delegation = event.get("delegation")
                if not isinstance(delegation, dict) or delegation.get("target") != "client":
                    raise ValueError("expected client delegation")
                request_id = delegation.get("id")
                if not isinstance(request_id, str) or not request_id.strip():
                    raise ValueError("missing client delegation")
                await socket.session.commentary.append(
                    delegation_id=request_id, content=NOT_EXECUTED
                )
                self.feedback_sent += 1

    async def run(self, offer: Offer, key: str):
        async with AsyncOpenAI(
            api_key=key,
            base_url="https://api.openai.com/v1",
            max_retries=0,
            timeout=10,
        ) as client:
            # 휴대폰이 연결 답을 받기 전에는 대화할 수 없으므로 준비 시간만 쓴 것으로 정산한다.
            self.seconds = MINIMUM_SECONDS
            try:
                result = await client.live.create(
                    session={
                        "model": "gpt-live-1.2",
                        "store": False,
                        "instructions": INSTRUCTIONS,
                        "audio": {"output": {"voice": VOICES[offer.voice]}},
                        "delegation": {"type": "client"},
                        "client": {
                            "data_channel": {
                                "allowed_client_events": [],
                                "allowed_server_events": [],
                            }
                        },
                    },
                    transport={"type": "webrtc", "sdp": offer.sdp},
                )
            except APIStatusError as exc:
                if 400 <= exc.status_code < 500:
                    self.seconds = 0
                raise
            # Attach before the phone can speak so the first delegation cannot be missed.
            async with client.live.sideband.connect(
                session_id=result.session.id,
                max_retries=0,
                websocket_connection_options={
                    "open_timeout": 5,
                    "close_timeout": 1,
                    "max_size": 1024 * 1024,
                },
            ) as socket:
                # 이제부터는 종료 사용량을 받아야 정산할 수 있다.
                self.seconds = None
                try:
                    yield _line(type="answer", sdp=result.transport.sdp)
                    async for line in self._listen(socket):
                        yield line
                finally:
                    await self._close(socket)


class LiveStream(StreamingResponse):
    # Include HTTP backpressure in the limit. Close on cancellation even at an ASGI send.
    def __init__(self, offer: Offer, clock: LiveTime | SharedLiveTime, duration: int, key: str):
        self.clock = clock
        self.call = Conversation(monotonic() + duration)
        super().__init__(
            self.call.run(offer, key),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def stream_response(self, send):
        try:
            async with aclosing(self.body_iterator), asyncio.timeout_at(self.call.deadline + 1):
                await super().stream_response(send)
        except CONNECTION_ERRORS:
            await send({"type": "http.response.body", "body": _line(type="end", reason="error")})
        finally:
            if isinstance(self.clock, LiveTime):
                logging.getLogger("uvicorn.error").warning(
                    "live_trial input_parts=%d output_parts=%d feedback_sent=%d",
                    self.call.input_parts,
                    self.call.output_parts,
                    self.call.feedback_sent,
                )
            if self.call.seconds is not None:
                with anyio.CancelScope(shield=True):
                    if isinstance(self.clock, SharedLiveTime):
                        await self.clock.finish(self.call.seconds)
                    else:
                        await asyncio.to_thread(self.clock.finish, self.call.seconds)


async def read_offer(request: Request, *, trial: bool = False) -> Offer:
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
    if not trial and (media != ["audio"] or offer.voice not in ("haetsal", "hanul")):
        raise HTTPException(422, "캐릭터의 음성 연결을 확인하세요.")
    return offer


async def mobile(request: Request, key: str):
    offer = await read_offer(request)
    clock = SharedLiveTime(
        request.state.storage.store, request.state.scope.user_id, offer.request_id
    )
    try:
        duration = await clock.reserve(datetime.now(KST))
    except (DatabaseError, PoolTimeout):
        raise HTTPException(503, "사용 시간을 확인할 수 없어요.") from None
    return LiveStream(offer, clock, duration, key)


def install(app: FastAPI, directory: Path) -> None:
    """Only the explicitly enabled, loopback phone lab registers this route."""

    @app.post(PATH, include_in_schema=False)
    async def connect(request: Request):
        if not getattr(request.state, "mobile_api", False):
            raise HTTPException(403, "시험용 앱 인증이 필요해요.")
        offer = await read_offer(request, trial=True)
        clock = LiveTime(
            directory / "live-voice.sqlite", request.state.scope.user_id, offer.request_id
        )
        try:
            duration = await asyncio.to_thread(clock.reserve, datetime.now(KST))
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "사용 시간을 확인할 수 없어요.") from None
        return LiveStream(offer, clock, duration, openai_api_key())
