"""Authenticated mobile first conversation. All state changes are scoped to one owner."""

import asyncio
import os
import re
from contextlib import aclosing, contextmanager
from datetime import UTC, datetime
from time import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, StrictBool

from app.contracts._base import Contract
from app.core.budget import KST
from app.core.config import ModelRole, ModelRoutes
from app.memory import conversation
from app.memory.extraction import judge
from app.memory.match import (
    END_QUESTION,
    SECONDS,
    Agent,
    Language,
    blocked,
    closing_turn,
    compose,
    opening,
)
from app.memory.match_store import Match, MatchStore
from app.memory.router import request_usage
from app.memory.store import MemoryStore

from . import live_voice
from .checkpoint import RuntimeStore
from .live_voice import VOICES, Offer, _line
from .match_voice import Interview
from .runs import run_capacity

router = APIRouter(prefix="/runs/match", tags=["첫 대화"])
SUPPORT = {"version": 1, "seconds": SECONDS, "voice": True}


def live_key():
    return os.getenv("HEARTS_MATCH_OPENAI_API_KEY", "").strip()


def enabled():
    if not (live_key() and conversation.enabled() and os.getenv("RUNTIME_DATABASE_URL")):
        return False
    routes = ModelRoutes.load()
    return routes.main != "mock" and (
        not routes.uses_openai(ModelRole.MEMORY_EXTRACT)
        or bool(os.getenv("OPENAI_API_KEY", "").strip())
    )


def available(request: Request) -> bool:
    return enabled() and live_available(request)


def live_available(request: Request) -> bool:
    return bool(
        live_key()
        and getattr(request.state, "mobile_api", False)
        and request.headers.getlist("x-hearts-platform") in (["ios"], ["android"])
        and isinstance(request.state.storage.store, RuntimeStore)
        and os.getenv("HEARTS_MATCH_USER_ID", "").strip().lower()
        in ("all", str(request.state.scope.user_id))
    )


@contextmanager
def _active(request: Request, label: Literal["음성 대화", "첫 대화 · 음성", "첫 대화 · 글"]):
    active = request.state.storage.live_conversations
    token = object()
    active[token] = request.state.scope, label, datetime.now(UTC)
    try:
        yield
    finally:
        del active[token]


async def _voice_events(request: Request, events, label: Literal["음성 대화", "첫 대화 · 음성"]):
    # 응답을 만든 시점이 아니라 실제 스트림 수명에 맞춘다. 전송 중 끊겨도 원래
    # 생성기에 aclose를 전달해 제공자 연결과 사용 시간 정리를 그대로 실행한다.
    with _active(request, label):
        async with aclosing(events):
            async for event in events:
                yield event


async def portrait_voice(request: Request):
    # Same authorized mobile audience and provider key, independent of interview state or memory.
    if not live_available(request):
        raise HTTPException(404, "실시간 음성 대화를 사용할 수 없어요.")
    if "x-iris-ai-consent" not in request.headers:
        raise HTTPException(428, "외부 AI 전송 동의가 필요해요.")
    response = await live_voice.mobile(request, live_key())
    response.body_iterator = _voice_events(request, response.body_iterator, "음성 대화")
    return response


def storage(request: Request) -> MatchStore:
    if not available(request):
        raise HTTPException(404, "첫 대화를 사용할 수 없어요.")
    return MatchStore(MemoryStore(request.state.storage.store, request.state.scope))


class Start(Contract):
    request_id: UUID
    mode: Literal["voice", "text"]
    agent: Agent
    language: Language = "ko"
    consent: StrictBool


class Message(Contract):
    request_id: UUID
    text: str = Field(min_length=1, max_length=2000)


class Decision(Contract):
    together: StrictBool


class Edit(Contract):
    fact: str = Field(pattern=r"^f[1-9][0-9]?$")
    text: str = Field(max_length=400)


class Confirmation(Contract):
    edits: list[Edit] = Field(max_length=16)


def existing(match: Match | None, match_id: UUID, *allowed: str) -> Match:
    if match is None:
        raise HTTPException(404, "대화를 찾지 못했어요.")
    match.require(match_id, *allowed)
    return match


async def snapshot(store: MatchStore, match: Match) -> dict:
    now = datetime.now(KST)
    result = match.response(now.timestamp())
    if match.status == "done" and match.completed and now.timestamp() - match.completed < 36 * 3600:
        result["morning"] = await store.morning(match, now)
    return result


@router.get("")
async def current(request: Request):
    store = storage(request)
    async with store.locked() as (conn, match):
        if not match:
            return {"status": "none"}
        if match.status == "talking" and not match.remaining(time()) and match.lease <= time():
            match.finish()
            await store.save(conn, match)
    return await snapshot(store, match)


@router.post("")
async def start(request: Request, body: Start):
    store = storage(request)
    if not body.consent:
        raise HTTPException(403, "대화에 동의해 주세요.")
    async with store.locked() as (conn, match):
        if match is None or (match.status == "declined" and match.request_id != body.request_id):
            await store.reserve(conn, body.request_id)
            match = Match(
                request_id=body.request_id,
                agent=body.agent,
                language=body.language,
                mode=body.mode,
                deadline=time() + SECONDS,
                assistant=opening(body.agent, body.language),
            )
            await store.save(conn, match)
        elif match.status == "talking" and match.lease <= time():
            if not match.remaining(time()):
                match.finish()
            elif match.mode != body.mode:
                match.mode = body.mode
                match.connection = None
            await store.save(conn, match)
    return await snapshot(store, match)


class MatchStream(StreamingResponse):
    async def stream_response(self, send):
        # The browser or phone may disconnect while ASGI is sending a caption.
        async with aclosing(self.body_iterator):
            async with asyncio.timeout(SECONDS + 40):
                await super().stream_response(send)


def stream(messages):
    return MatchStream(
        messages,
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/{match_id}/voice")
async def voice(request: Request, match_id: UUID, body: Offer):
    store = storage(request)
    if not body.consent:
        raise HTTPException(403, "음성 전송에 동의해 주세요.")
    if not body.sdp.startswith("v=0") or re.findall(r"^m=(\S+)", body.sdp, re.MULTILINE) != [
        "audio"
    ]:
        raise HTTPException(422, "음성 연결만 사용할 수 있어요.")
    async with store.locked() as (conn, match):
        match = existing(match, match_id, "talking")
        if match.mode != "voice" or match.lease > time() or not match.remaining(time()):
            raise HTTPException(409, "연결 상태를 확인하세요.")
        if match.connections >= 5:
            raise HTTPException(429, "글로 이어가 주세요.")
        match.connection = body.request_id
        match.connections += 1
        match.lease = time() + 35
        await store.save(conn, match)
    interview = Interview(store, match, request_usage(request))

    events = interview.run(body.sdp, live_key(), voice=VOICES[body.voice])
    return stream(_voice_events(request, events, "첫 대화 · 음성"))


async def text_events(match: Match, message: Message):
    yield _line(type="clock", seconds_left=match.remaining(time()))
    if match.status != "talking":
        yield _line(type="verdict", together=match.status == "decide", name=match.draft.name)
    else:
        yield _line(type="user", text=message.text)
        yield _line(type="assistant", text=match.assistant)
    yield _line(type="end", reason="turn")


@router.post("/{match_id}/messages")
async def message(request: Request, match_id: UUID, body: Message):
    store = storage(request)
    if blocked(body.text) or not body.text.strip():
        raise HTTPException(422, "개인정보를 빼고 입력하세요.")
    async with store.locked() as (conn, match):
        match = existing(match, match_id, "talking", "decide", "declined")
        if match.mode != "text":
            raise HTTPException(409, "진행 중인 대화가 있어요.")
        if match.status != "talking":
            return stream(text_events(match, body))
        if match.lease > time():
            raise HTTPException(409, "진행 중인 대화가 있어요.")
        remaining = match.remaining(time())
        if remaining and body.request_id in match.messages:
            return stream(text_events(match, body))
        intent = closing_turn(match.assistant, body.text)
        if not remaining or intent == "finish":
            match.finish()
            await store.save(conn, match)
            return stream(text_events(match, body))
        if len(match.messages) >= 80:
            raise HTTPException(429, "대화 입력 한도를 넘었어요.")
        if intent == "confirm":
            match.assistant = END_QUESTION[match.language]
            match.messages.append(body.request_id)
            await store.save(conn, match)
            return stream(text_events(match, body))
        match.lease = time() + 30
        await store.save(conn, match)
    try:
        with _active(request, "첫 대화 · 글"):
            draft, assistant = await compose(
                request_usage(request),
                match.agent,
                match.language,
                match.remaining(time()),
                match.draft,
                match.assistant,
                body.text,
                text=True,
            )
    except Exception:
        async with store.locked() as (conn, latest):
            if latest and latest.id == match_id and latest.revision == match.revision:
                latest.lease = 0
                await store.save(conn, latest)
        raise HTTPException(503, "답을 만들지 못했어요. 다시 시도해 주세요.") from None
    async with store.locked() as (conn, latest):
        latest = existing(latest, match_id, "talking")
        if match.revision != latest.revision:
            raise HTTPException(409, "대화 상태가 바뀌었어요.")
        latest.draft = draft
        latest.assistant = assistant
        latest.messages.append(body.request_id)
        latest.lease = 0
        if not latest.remaining(time()):
            latest.finish()
        await store.save(conn, latest)
    return stream(text_events(latest, body))


@router.post("/{match_id}/decision")
async def decide(request: Request, match_id: UUID, body: Decision):
    store = storage(request)
    async with store.locked() as (conn, match):
        if body.together:
            match = existing(match, match_id, "decide", "review")
            match.status = "review"
        else:
            match = existing(match, match_id, "talking", "decide", "review", "declined")
            match.status = "declined"
            match.forget()
        await store.save(conn, match)
        return match.response(time())


@router.get("/{match_id}/review")
async def review(request: Request, match_id: UUID):
    async with storage(request).locked() as (_, match):
        return {"segments": existing(match, match_id, "review").draft.segments}


@router.put("/{match_id}/review")
async def confirm(request: Request, match_id: UUID, body: Confirmation):
    store = storage(request)
    async with store.locked() as (_, match):
        match = existing(match, match_id, "review", "done")
    if match.status == "done":
        return await snapshot(store, match)
    edits = {edit.fact: edit.text.strip() for edit in body.edits}
    if len(edits) != len(body.edits) or any(int(k[1:]) > len(match.draft.facts) for k in edits):
        raise HTTPException(422, "강조한 말만 고칠 수 있어요.")
    if any(blocked(value) for value in edits.values()):
        raise HTTPException(422, "개인정보를 빼고 입력하세요.")
    if any(edits.values()):
        capacity = run_capacity()
        if capacity.full:
            raise HTTPException(429, "잠시 후 다시 시도해 주세요.")
        slot = capacity.reserve()
        try:
            async with asyncio.timeout(25):
                for value in edits.values():
                    if value:
                        result = await judge(value, request_usage(request))
                        if result.sensitive or not result.about_user:
                            raise HTTPException(422, "본인의 일반적인 취향만 저장할 수 있어요.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "민감정보 검사를 마치지 못했어요.") from None
        finally:
            capacity.release(slot)
    async with store.locked() as (conn, latest):
        latest = existing(latest, match_id, "review", "done")
        if latest.status == "review":
            await store.commit(conn, latest, edits, datetime.now(KST))
    request.state.storage.evidence_changed(request.state.scope)
    return await snapshot(store, latest)


@router.get("/{match_id}/morning")
async def morning(request: Request, match_id: UUID):
    store = storage(request)
    async with store.locked() as (_, match):
        match = existing(match, match_id, "done")
    return await store.morning(match, datetime.now(KST))
