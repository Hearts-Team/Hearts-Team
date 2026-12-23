"""음성 모드는 실제 AWS 요청 없이 스트림 경계와 실행 순서를 검증한다."""

import asyncio
import base64
import io
import json
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import boto3
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessageChunk

from app.contracts import Scope
from app.interaction import voice
from app.playground import app
from app.runtime import runs
from app.runtime.demo import DemoModel


@pytest.fixture
def client():
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        yield client


@pytest.fixture
def polly(monkeypatch):
    client = Mock()
    client.synthesize_speech.side_effect = lambda **kw: {"AudioStream": io.BytesIO(b"\x01\x02")}
    monkeypatch.setattr(voice, "_polly_client", lambda: client)
    return client


def parse(stream):
    events = []
    for block in stream.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        if "data" in fields:
            events.append((fields.get("event", "trace"), json.loads(fields["data"])))
    return events


def submit(client, **options):
    response = client.post("/runs", json={"message": "화요일 일정", **options})
    assert response.status_code == 202
    return "/runs/" + response.json()["run_id"]


def test_voice_is_strict_opt_in(client, monkeypatch):
    aws = Mock(side_effect=AssertionError("offline"))
    monkeypatch.setattr(boto3.Session, "client", aws)
    for value in [1, "true", None]:
        assert client.post("/runs", json={"message": "테스트", "voice": value}).status_code == 422
    for options in [{}, {"voice": False}, {"voice": True}]:
        path = submit(client, mode="mock", **options)
        events = parse(client.get(path + "/events").text)
        sentences = [d["text"] for name, d in events if name == "sentence"]
        expected = ["조회한 일정은 다음과 같습니다.", "화요일 오전 10시 팀 회의"]
        assert sentences == (expected if options.get("voice") else [])
        assert events[-1][1]["message"] == "\n".join(expected)
        assert not any(name.startswith("audio") for name, _ in events)
    aws.assert_not_called()


def test_bedrock_text_request_does_not_stream_or_use_polly(client, monkeypatch, polly):
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    for params in [{}, {"voice": False}]:
        events = parse(client.get(submit(client, **params) + "/events").text)
        assert all(name == "trace" for name, _ in events[:-1])
        assert events[-1][1]["summary"]["model_calls"] == 2
    polly.synthesize_speech.assert_not_called()


def test_first_audio_precedes_next_sentence_and_end_of_audio_stream(monkeypatch, polly):
    # 첫 오디오를 받기 전에는 다음 모델 청크와 다음 PCM 블록을 모두 막아 둔다.
    release = Event()

    class Audio(io.BytesIO):
        def read(self, size):
            if self.tell():
                assert release.wait(5)
            return super().read(size)

    audio = Audio(b"\x12\x34" * (voice.CHUNK_BYTES // 2 + 1))
    polly.synthesize_speech.side_effect = [
        {"AudioStream": audio},
        {"AudioStream": io.BytesIO(b"\x56\x78")},
    ]

    async def stream(self, messages):
        yield AIMessageChunk(content="첫 문")
        yield AIMessageChunk(content="장입니다.")
        assert await asyncio.to_thread(release.wait, 5)
        yield AIMessageChunk(content=" 두 번째입니다")

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())

    async def scenario():
        run = runs.Run("질문", "bedrock", Scope(user_id=uuid4(), assistant_id=uuid4()), voice=True)
        try:
            async with asyncio.timeout(4):
                async for frame in run.stream(0):
                    if "event: audio\n" in frame:
                        assert run.result is None and not release.is_set()
                        assert base64.b64decode(parse(frame)[0][1]["audio"]) == b"\x12\x34" * 1600
                        break
                else:
                    pytest.fail("첫 문장 음성이 도착하지 않았습니다.")
        finally:
            release.set()
            await run.worker
        assert audio.closed
        all_events = parse("".join([frame async for frame in run.stream(0)]))
        media = [(name, data["sentence_id"]) for name, data in all_events if "sentence_id" in data]
        assert [pair for pair in media if pair[0] != "sentence"] == [
            ("audio", 1),
            ("audio", 1),
            ("audio_end", 1),
            ("audio", 2),
            ("audio_end", 2),
        ]
        assert all_events[-1][1]["message"] == "첫 문장입니다. 두 번째입니다"
        offset = next(i for i, (name, _) in enumerate(all_events, 1) if name == "audio")
        resumed = parse("".join([frame async for frame in run.stream(offset)]))
        assert resumed == all_events[offset:]
        assert polly.synthesize_speech.call_count == 2

    asyncio.run(scenario())


def test_audio_limit_stops_only_speech(monkeypatch, polly):
    monkeypatch.setattr(voice, "MAX_SYNTHESIS_CALLS", 1)
    emit = Mock()

    async def scenario():
        output = voice.VoiceOutput(emit, synthesize=True)
        output.feed("첫 문장!두 번째 문장? 마지막 문장")
        await output.finish()

    asyncio.run(scenario())
    polly.synthesize_speech.assert_called_once()
    assert [call.kwargs["text"] for call in emit.call_args_list if call.args == ("sentence",)] == [
        "첫 문장!",
        "두 번째 문장?",
        "마지막 문장",
    ]
    emit.assert_called_with("audio_error", sentence_id=2)


def test_polly_failure_keeps_text_and_replays_without_new_requests(
    client, monkeypatch, polly, caplog
):
    async def stream(self, messages):
        for part in ["수치는 3.", "14입니다. 괜찮나요?", "\n마지막 줄"]:
            yield AIMessageChunk(content=part)

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    polly.synthesize_speech.side_effect = RuntimeError("private-error")
    path = submit(client, voice=True)
    raw = client.get(path + "/events").text
    events = parse(raw)
    assert "private-error" not in raw + caplog.text
    assert [d["text"] for name, d in events if name == "sentence"] == [
        "수치는 3.14입니다.",
        "괜찮나요?",
        "마지막 줄",
    ]
    assert [name for name, _ in events].count("audio_error") == 1
    assert events[-1] == ("result", client.get(path).json())
    assert events[-1][1]["status"] == "completed"
    assert events[-1][1]["summary"]["event_type"] == "task_completed"
    offset = next(i for i, (name, _) in enumerate(events, 1) if name == "sentence")
    replay = client.get(path + "/events", headers={"Last-Event-ID": str(offset)})
    assert parse(replay.text) == events[offset:]
    polly.synthesize_speech.assert_called_once()


def test_cancellation_before_sentence_drops_buffer(client, monkeypatch, polly):
    started = Event()

    async def stream(self, messages):
        yield AIMessageChunk(content="미완성")
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    path = submit(client, voice=True)
    assert started.wait(3)
    assert client.post(path + "/cancel").json()["status"] == "cancelled"
    raw = client.get(path + "/events").text
    assert "task_cancelled" in raw and "미완성" not in raw
    polly.synthesize_speech.assert_not_called()


def test_cancel_during_last_audio_closes_stream_and_cancels_task(client, monkeypatch, polly):
    reading = Event()
    release = Event()

    class Audio(io.BytesIO):
        def read(self, size):
            reading.set()
            assert release.wait(5)
            return b""

        def close(self):
            release.set()
            super().close()

    async def stream(self, messages):
        yield AIMessageChunk(content="마지막 문장")

    audio = Audio()
    polly.synthesize_speech.side_effect = [{"AudioStream": audio}]
    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    path = submit(client, voice=True)
    try:
        assert reading.wait(3)
        result = client.post(path + "/cancel").json()
        assert result["status"] == "cancelled"
        assert result["summary"]["event_type"] == "task_cancelled"
        assert audio.closed
        polly.close.assert_called_once()
        raw = client.get(path + "/events").text
        assert "task_completed" not in raw and "event: audio" not in raw
    finally:
        release.set()


def test_cancel_before_polly_responds_closes_late_body(polly):
    started, release, closed = Event(), Event(), Event()
    body = Mock()
    body.close.side_effect = closed.set

    def synthesize(**kwargs):
        started.set()
        assert release.wait(5)
        return {"AudioStream": body}

    polly.synthesize_speech.side_effect = synthesize

    async def scenario():
        emit = Mock()
        output = voice.VoiceOutput(emit, synthesize=True)
        output.feed("첫 문장. 다음 문장.")
        try:
            assert await asyncio.to_thread(started.wait, 3)
            await output.cancel()
        finally:
            release.set()
        assert await asyncio.to_thread(closed.wait, 2)
        body.read.assert_not_called()
        polly.synthesize_speech.assert_called_once()
        assert [call.args[0] for call in emit.call_args_list] == ["sentence", "sentence"]

    asyncio.run(scenario())


def test_bad_stream_does_not_speak_incomplete_tail(client, monkeypatch, polly):
    async def stream(self, messages):
        yield AIMessageChunk(content="미완성")
        yield AIMessageChunk(content="", response_metadata={"stopReason": "max_tokens"})

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    raw = client.get(submit(client, voice=True) + "/events").text
    assert "task_failed" in raw and "미완성" not in raw
    polly.synthesize_speech.assert_not_called()
