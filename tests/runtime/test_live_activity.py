"""음성 스트림과 첫 대화는 처리 중에만 해당 앱 계정에 표시한다."""

import asyncio
from contextlib import asynccontextmanager
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import Request

from app.runtime import live_voice, match
from app.runtime.account_activity import account_activity
from app.runtime.checkpoint import memory_storage

from .run_helpers import new_scope


def _conversation(monkeypatch, mode):
    request = Request({"type": "http", "headers": [(b"x-iris-ai-consent", b"1")]})
    request.state.storage = memory_storage()
    request.state.scope = new_scope()
    request.state.runs = {}
    state = match.Match(
        request_id=uuid4(), agent="moonhalo", language="ko", mode=mode, deadline=time() + 60
    )

    @asynccontextmanager
    async def locked():
        yield None, state

    store = SimpleNamespace(locked=locked, save=AsyncMock())
    monkeypatch.setattr(match, "storage", lambda request: store)
    monkeypatch.setattr(match, "request_usage", lambda request: None)
    return request, state


async def _check(request, label):
    rows = await account_activity(
        request,
        {"mine": (request.state.scope, new_scope()), "other": (new_scope(), new_scope())},
    )
    assert not rows["other"]["current"]
    (task,) = rows["mine"]["current"]
    assert task["at"] is not None
    assert task == {"channel": "app", "status": "running", "action": label, "at": task["at"]}


@pytest.mark.parametrize("first", [True, False])
def test_voice_active_until_stream_disconnect(monkeypatch, first):
    async def scenario():
        request, state = _conversation(monkeypatch, "voice")
        body = live_voice.Offer(request_id=uuid4(), consent=True, sdp="v=0\r\nm=audio 9\r\n")
        closed = asyncio.Event()

        async def events(*args, **kwargs):
            try:
                yield b"synthetic"
            finally:
                closed.set()

        if first:
            monkeypatch.setattr(match.Interview, "run", events)
            response = await match.voice(request, state.id, body)
        else:
            monkeypatch.setattr(match, "live_available", lambda request: True)
            monkeypatch.setattr(live_voice.Conversation, "run", events)
            stream = live_voice.LiveStream(body, None, 30, "")
            monkeypatch.setattr(live_voice, "mobile", AsyncMock(return_value=stream))
            response = await match.portrait_voice(request)
        assert not request.state.storage.live_conversations

        async def send(event):
            if event.get("body"):
                await _check(request, "첫 대화 · 음성" if first else "음성 대화")
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await response.stream_response(send)
        assert closed.is_set()
        assert not request.state.storage.live_conversations

    asyncio.run(scenario())


def test_first_text_only_while_composing(monkeypatch):
    async def scenario():
        request, state = _conversation(monkeypatch, "text")

        async def compose(*args, **kwargs):
            await _check(request, "첫 대화 · 글")
            return state.draft, "테스트 답변"

        monkeypatch.setattr(match, "compose", compose)
        await match.message(request, state.id, match.Message(request_id=uuid4(), text="테스트"))
        assert state.assistant == "테스트 답변"
        assert not request.state.storage.live_conversations

    asyncio.run(scenario())
