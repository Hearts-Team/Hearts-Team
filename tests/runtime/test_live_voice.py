"""No microphone, generated speech, external connection or provider credential."""

import asyncio
import json
from datetime import datetime, timedelta
from uuid import uuid4

import httpx2
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from openai.resources.live.sideband import AsyncSidebandConnectionManager

from app.core.budget import KST
from app.core.developer_keys import issue
from app.playground import install_playground
from app.runtime import live_voice
from app.runtime.live_time import DAILY_SECONDS, LiveTime
from tools.phone_lab.proxy import PhoneProxy


def test_time_is_shared_across_requests_not_accounts_and_resets_at_korean_midnight(tmp_path):
    now = datetime(2026, 12, 30, 14, 0, tzinfo=KST)
    path = tmp_path / "trial.sqlite"
    first = LiveTime(path, uuid4(), uuid4())
    second = LiveTime(path, first.owner, uuid4())
    assert first.reserve(now) == DAILY_SECONDS
    with pytest.raises(HTTPException) as busy:
        second.reserve(now)
    assert busy.value.status_code == 409
    assert LiveTime(path, uuid4(), uuid4()).reserve(now) == DAILY_SECONDS
    first.finish(DAILY_SECONDS - 15)
    first.finish(0)  # A duplicate close cannot restore time.
    assert second.reserve(now) == 15
    second.finish(15)
    with pytest.raises(HTTPException) as over:
        LiveTime(path, first.owner, uuid4()).reserve(now)
    assert over.value.status_code == 429
    assert LiveTime(path, first.owner, uuid4()).reserve(now + timedelta(hours=10)) == DAILY_SECONDS


@pytest.fixture
def app(tmp_path, engine, proxy):
    service = FastAPI()
    live_voice.install(service, tmp_path)
    install_playground(service, shared=True)
    lab = PhoneProxy(service, proxy["X-Hearts-Proxy-Key"], lambda: "", "")
    lab.exact.add(live_voice.PATH)
    return lab


def offer():
    return {
        "request_id": str(uuid4()),
        "consent": True,
        "sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
    }


def test_rejects_unauthorized_or_invalid_offers_without_echo(app, engine):
    with TestClient(app) as client:
        assert client.post(live_voice.PATH, json=offer()).status_code == 401
        client.headers["x-api-key"] = issue(engine, "trial").api_key
        for changes, status in (
            ({"consent": False}, 403),
            ({"consent": 1}, 422),
            ({"sdp": "private"}, 422),
            ({"sdp": offer()["sdp"] + "m=video 9 private"}, 422),
            ({"sdp": "private" * 12000}, 413),
            ({"tools": ["private"]}, 422),
        ):
            result = client.post(live_voice.PATH, json=offer() | changes)
            assert result.status_code == status
            assert "private" not in result.text


class Transport:
    """Use SDK serialization, replacing only HTTP and WebSocket I/O."""

    def __init__(self):
        self.requests = []
        self.sent = []
        self.incoming = asyncio.Queue()

    def emit(self, kind, **data):
        self.incoming.put_nowait(json.dumps({"type": kind, **data}).encode())

    async def recv(self, *, decode):
        return await self.incoming.get()

    async def send(self, data):
        command = json.loads(data)
        self.sent.append(command)
        if command["type"] == "session.close":
            self.emit("session.closed", reason="close_requested", usage={"seconds": 28})

    async def close(self, **kwargs):
        pass


@pytest.fixture
def transport(monkeypatch):
    transport = Transport()

    async def create(client, request, **kwargs):
        assert str(request.url) == "https://api.openai.com/v1/live/sessions"
        transport.requests.append(json.loads(request.content))
        return httpx2.Response(
            201,
            request=request,
            json={
                "session": {"id": "test_session"},
                "transport": {"type": "webrtc", "sdp": "answer"},
            },
        )

    async def attach(manager, *args):
        return transport

    monkeypatch.setenv("OPENAI_API_KEY", "offline-only")
    monkeypatch.setattr(httpx2.AsyncClient, "send", create)
    monkeypatch.setattr(AsyncSidebandConnectionManager, "_connect_ws", attach)
    return transport


def test_qa_stream_never_forwards_mic_or_executes_delegation(app, engine, transport, caplog):
    transport.emit("session.started")
    transport.emit("session.input_audio.append", audio="private")
    transport.emit("session.input_transcript.delta", delta="시험")
    # No audio timestamps or complete sentences required. Never relay sideband audio.
    transport.emit("session.output_transcript.delta", delta="틀었")
    transport.emit("session.output_audio.delta", delta="private")
    transport.emit("session.output_transcript.delta", delta="어요.")
    transport.emit("session.delegation.created", delegation={"id": "trial", "target": "client"})
    transport.emit("session.output_transcript.delta", delta="정정할게요. 시작하지 않았어요.")
    transport.emit("session.closed", reason="remote_hangup", usage={"seconds": 17})
    payload = offer()
    with TestClient(app, headers={"X-API-Key": issue(engine, "trial").api_key}) as client:
        result = client.post(live_voice.PATH, json=payload)
        assert [json.loads(line) for line in result.iter_lines()] == [
            {"type": "answer", "sdp": "answer"},
            {"type": "ready"},
            {"type": "user", "text": "시험"},
            {"type": "assistant", "text": "틀었"},
            {"type": "assistant", "text": "어요."},
            {"type": "assistant", "text": "정정할게요. 시작하지 않았어요."},
            {"type": "end", "reason": "closed"},
        ]
        assert client.post(live_voice.PATH, json=payload).status_code == 409
    assert "live_trial input_parts=1 output_parts=3 feedback_sent=1" in caplog.text
    assert not any(part in caplog.text for part in ("private", "시험", "틀었", "정정할게요"))
    (sent,) = transport.requests
    assert sent["session"]["store"] is False
    assert sent["session"]["delegation"] == {"type": "client"}
    (feedback,) = transport.sent
    assert feedback["type"] == "session.commentary.append"
    assert feedback["delegation_id"] == "trial"
    for text in (sent["session"]["instructions"], feedback["content"]):
        assert "Iris" in text and "Hearts" not in text
    assert "시작하지 않았습니다" in feedback["content"]


def test_each_delegation_gets_its_own_result_without_transcripts(app, engine, transport):
    transport.emit("session.started")
    for request in ("one", "two"):
        transport.emit("session.delegation.created", delegation={"id": request, "target": "client"})
    transport.emit("session.closed", reason="remote_hangup", usage={"seconds": 15})
    with TestClient(app, headers={"X-API-Key": issue(engine, "trial").api_key}) as client:
        result = client.post(live_voice.PATH, json=offer())
        assert [json.loads(line)["type"] for line in result.iter_lines()] == [
            "answer",
            "ready",
            "end",
        ]
    assert [command["delegation_id"] for command in transport.sent] == ["one", "two"]


def test_missing_final_usage_blocks_reconnection(app, engine, transport):
    transport.emit("session.started")
    transport.emit("session.closed", reason="connection_lost")
    with TestClient(app, headers={"X-API-Key": issue(engine, "trial").api_key}) as client:
        result = client.post(live_voice.PATH, json=offer())
        assert json.loads(result.text.splitlines()[-1]) == {"type": "end", "reason": "error"}
        assert client.post(live_voice.PATH, json=offer()).status_code == 409
    assert len(transport.requests) == 1


@pytest.mark.parametrize("step", ["create", "attach"])
def test_failure_before_the_answer_only_charges_the_setup(
    app, engine, transport, monkeypatch, step
):
    async def fail(*args, **kwargs):
        raise httpx2.ConnectError("offline") if step == "create" else TimeoutError

    with TestClient(app, headers={"X-API-Key": issue(engine, "trial").api_key}) as client:
        with monkeypatch.context() as patch:
            if step == "create":
                patch.setattr(httpx2.AsyncClient, "send", fail)
            else:
                patch.setattr(AsyncSidebandConnectionManager, "_connect_ws", fail)
            result = client.post(live_voice.PATH, json=offer())
            assert json.loads(result.text) == {"type": "end", "reason": "error"}
        transport.emit("session.started")
        transport.emit("session.closed", reason="remote_hangup", usage={"seconds": 20})
        assert '"answer"' in client.post(live_voice.PATH, json=offer()).text


def test_leaving_while_connecting_does_not_block_the_day(tmp_path, transport, monkeypatch):
    async def scenario():
        clock = LiveTime(tmp_path / "time.sqlite", uuid4(), uuid4())
        now = datetime.now(KST).replace(hour=8)
        duration = clock.reserve(now)
        waiting = asyncio.Event()

        async def create(client, request, **kwargs):
            waiting.set()
            await asyncio.Future()

        monkeypatch.setattr(httpx2.AsyncClient, "send", create)
        response = live_voice.LiveStream(
            live_voice.Offer(**offer()), clock, duration, "offline-only"
        )

        async def send(event):
            pass

        task = asyncio.create_task(response.stream_response(send))
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert LiveTime(clock.path, clock.owner, uuid4()).reserve(now) == DAILY_SECONDS - 15

    asyncio.run(scenario())


def test_stop_is_a_whole_utterance_and_closes_the_provider(app, engine, transport, monkeypatch):
    ticks = iter([0, 0, 0, 0.1, 0.2, 0.3, 0.4, 1.4, 2.4])
    start = live_voice.monotonic()
    monkeypatch.setattr(live_voice, "monotonic", lambda: start + next(ticks))
    transport.emit("session.started")
    for part in ("그", "만", "해도 괜찮아요"):
        transport.emit("session.input_transcript.delta", delta=part)
    transport.emit("session.delegation.created", delegation={"id": "trial", "target": "client"})
    transport.emit("session.input_transcript.delta", delta="그만.")
    with TestClient(app, headers={"X-API-Key": issue(engine, "trial").api_key}) as client:
        result = client.post(live_voice.PATH, json=offer())
        assert json.loads(result.text.splitlines()[-1]) == {"type": "end", "reason": "stop"}
    assert [event["type"] for event in transport.sent] == [
        "session.commentary.append",
        "session.close",
    ]


def test_client_disconnect_stops_provider_and_settles_time(tmp_path, transport):
    async def scenario():
        clock = LiveTime(tmp_path / "time.sqlite", uuid4(), uuid4())
        now = datetime.now(KST).replace(hour=8)
        duration = clock.reserve(now)
        response = live_voice.LiveStream(
            live_voice.Offer(**offer()), clock, duration, "offline-only"
        )
        transport.emit("session.started")
        connected = asyncio.Event()

        async def send(event):
            if b'"ready"' in event.get("body", b""):
                connected.set()
                await asyncio.Future()

        task = asyncio.create_task(response.stream_response(send))
        await asyncio.wait_for(connected.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [event["type"] for event in transport.sent] == ["session.close"]
        assert LiveTime(clock.path, clock.owner, uuid4()).reserve(now) == DAILY_SECONDS - 28

    asyncio.run(scenario())
