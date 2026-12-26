"""실제 AWS나 ElevenLabs 호출 없이 음성 요청, 스트림 경계와 실행 순서를 검증한다."""

import asyncio
import base64
import json
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import boto3
import httpx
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
def streaming_client(client, monkeypatch):
    async def stream(self, messages, *, max_tokens):
        yield AIMessageChunk(content="첫 문장입니다.")
        yield AIMessageChunk(content=" 다음 문장입니다.")

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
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


def test_voice_is_strict_opt_in(client, monkeypatch, elevenlabs):
    aws = Mock(side_effect=AssertionError("offline"))
    monkeypatch.setattr(boto3.Session, "client", aws)
    for value in [1, "true", None]:
        assert client.post("/runs", json={"message": "테스트", "voice": value}).status_code == 422
    for invalid in [
        {"voice_character": "unknown"},
        {"voice_character": None},
        {"voice_id": "untrusted"},
        {"model_id": "eleven_v4_turbo"},
    ]:
        data = {"message": "테스트", "voice": True, **invalid}
        assert client.post("/runs", json=data).status_code == 422
    for options in [{}, {"voice": False}, {"voice": True, "voice_character": "man"}]:
        path = submit(client, mode="mock", **options)
        events = parse(client.get(path + "/events").text)
        sentences = [d["text"] for name, d in events if name == "sentence"]
        expected = ["조회한 일정은 다음과 같습니다.", "화요일 오전 10시 팀 회의"]
        assert sentences == (expected if options.get("voice") else [])
        assert events[-1][1]["message"] == "\n".join(expected)
        assert not any(name.startswith("audio") for name, _ in events)
    aws.assert_not_called()
    elevenlabs.assert_not_awaited()


def test_bedrock_text_request_does_not_stream_or_synthesize(client, monkeypatch, elevenlabs):
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    for params in [{}, {"voice": False}, {"voice_character": "man"}]:
        events = parse(client.get(submit(client, **params) + "/events").text)
        assert all(name == "trace" for name, _ in events[:-1])
        assert events[-1][1]["summary"]["model_calls"] == 2
    elevenlabs.assert_not_awaited()


@pytest.mark.parametrize(
    ("options", "voice_id"),
    [
        ({}, "uyVNoMrnUku1dZyVEXwD"),
        ({"voice_character": "woman"}, "uyVNoMrnUku1dZyVEXwD"),
        ({"voice_character": "man"}, "PDoCXqBQFGsvfO0hNkEs"),
    ],
)
def test_voice_character_pins_every_sentence_to_v4(
    streaming_client, monkeypatch, elevenlabs, options, voice_id
):
    monkeypatch.setenv("ELEVENLABS_MODEL_ID", "eleven_v4_turbo")
    path = submit(streaming_client, voice=True, **options)
    raw = streaming_client.get(path + "/events").text
    sentences = [d["text"] for name, d in parse(raw) if name == "sentence"]
    assert len(sentences) == elevenlabs.await_count == raw.count("event: audio_end") == 2
    for call, text in zip(elevenlabs.await_args_list, sentences, strict=True):
        request = call.args[0]
        assert request.method == "POST"
        assert str(request.url) == (
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format=pcm_16000"
        )
        assert request.headers["xi-api-key"] == "test-only"
        assert json.loads(request.content) == {"model_id": "eleven_v4", "text": text}
    assert "test-only" not in raw and voice_id not in raw


def test_first_audio_precedes_next_sentence_and_end_of_audio_stream(monkeypatch, elevenlabs):
    # 첫 오디오를 받기 전에는 다음 모델 청크와 다음 PCM 블록을 모두 막아 둔다.
    release = asyncio.Event()

    class Audio(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"\x12"
            yield b"\x34" + b"\x12\x34" * (voice.CHUNK_BYTES // 2 - 1)
            await release.wait()
            yield b"\x12\x34"

    audio = httpx.Response(200, stream=Audio())
    elevenlabs.side_effect = [audio, httpx.Response(200, content=b"\x56\x78")]

    async def stream(self, messages, *, max_tokens):
        yield AIMessageChunk(content="첫 문")
        yield AIMessageChunk(content="장입니다.")
        await release.wait()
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
        assert audio.is_closed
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
        assert elevenlabs.await_count == 2

    asyncio.run(scenario())


def test_voice_groups_short_sentences_and_list_numbers(client, monkeypatch, elevenlabs):
    parts = ["세 가지예요.\n1.", " 우산을 챙겨요.\n2. 편한 신발을 신어요.\n", "3", ". 물도 챙겨요."]

    async def stream(self, messages, *, max_tokens):
        for part in parts:
            yield AIMessageChunk(content=part)

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    path = submit(client, voice=True)
    events = parse(client.get(path + "/events").text)
    expected = ["세 가지예요.", "1. 우산을 챙겨요. 2. 편한 신발을 신어요. 3. 물도 챙겨요."]
    assert [d["text"] for name, d in events if name == "sentence"] == expected
    assert [json.loads(c.args[0].content)["text"] for c in elevenlabs.await_args_list] == expected
    for event in ("sentence", "audio", "audio_end"):
        assert [d["sentence_id"] for name, d in events if name == event] == [1, 2]
    assert events[-1][1]["message"] == "".join(parts)


def test_group_size_and_timeout_do_not_hold_up_speech(monkeypatch, elevenlabs):
    monkeypatch.setattr(voice, "GROUP_WAIT_SECONDS", 0.01)
    long_text = "가" * voice.MAX_GROUP_CHARS + "."
    captions = []
    ready = asyncio.Event()

    def emit(name, **data):
        if name == "sentence":
            captions.append(data["text"])
        if name == "audio_end" and data["sentence_id"] == 5:
            ready.set()

    async def scenario():
        output = voice.VoiceOutput(emit, synthesize=True)
        output.feed("시작. 가. 나. 다. 라. " + long_text + " 다음.")
        assert captions == ["시작.", "가. 나. 다.", "라.", long_text]
        # 모델이 멈춰 있어도 다음 묶음의 음성이 먼저 도착한다.
        await asyncio.wait_for(ready.wait(), 3)
        output.feed(" 마지막. 줄")
        await output.finish()

    asyncio.run(scenario())
    assert captions == ["시작.", "가. 나. 다.", "라.", long_text, "다음.", "마지막. 줄"]
    assert elevenlabs.await_count == len(captions)


def test_audio_limit_stops_only_speech(monkeypatch, elevenlabs):
    monkeypatch.setattr(voice, "MAX_SYNTHESIS_CALLS", 1)
    emit = Mock()

    async def scenario():
        output = voice.VoiceOutput(emit, synthesize=True)
        output.feed("첫 문장!두 번째 문장? 마지막 문장")
        await output.finish()

    asyncio.run(scenario())
    elevenlabs.assert_awaited_once()
    assert [call.kwargs["text"] for call in emit.call_args_list if call.args == ("sentence",)] == [
        "첫 문장!",
        "두 번째 문장? 마지막 문장",
    ]
    emit.assert_called_with("audio_error", sentence_id=2)


def test_v4_failure_keeps_text_and_replays_without_new_requests(
    client, monkeypatch, elevenlabs, caplog, run_logs
):
    async def stream(self, messages, *, max_tokens):
        for part in ["수치는 3.", "14입니다. 괜찮나요?", "\n마지막 줄"]:
            yield AIMessageChunk(content=part)

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    elevenlabs.side_effect = [httpx.Response(403, text="private-error")]
    path = submit(client, voice=True)
    raw = client.get(path + "/events").text
    events = parse(raw)
    assert "private-error" not in raw + caplog.text and "test-only" not in raw + caplog.text
    assert "HTTP 403" in caplog.text
    logs = run_logs()
    assert [r["status"] for r in logs if r["stage"] == "speech"] == ["started", "failed"]
    assert {r["run_id"] for r in logs} == {path.split("/")[-1]}
    assert "수치는" not in str(logs) and "마지막 줄" not in str(logs)
    assert [d["text"] for name, d in events if name == "sentence"] == [
        "수치는 3.14입니다.",
        "괜찮나요? 마지막 줄",
    ]
    assert [name for name, _ in events].count("audio_error") == 1
    assert events[-1] == ("result", client.get(path).json())
    assert events[-1][1]["status"] == "completed"
    assert events[-1][1]["summary"]["event_type"] == "task_completed"
    offset = next(i for i, (name, _) in enumerate(events, 1) if name == "sentence")
    replay = client.get(path + "/events", headers={"Last-Event-ID": str(offset)})
    assert parse(replay.text) == events[offset:]
    elevenlabs.assert_awaited_once()


def test_cancellation_before_sentence_drops_buffer(client, monkeypatch, elevenlabs):
    started = Event()

    async def stream(self, messages, *, max_tokens):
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
    elevenlabs.assert_not_awaited()


def test_cancel_during_last_audio_closes_stream_and_cancels_task(client, monkeypatch, elevenlabs):
    reading = Event()

    class Audio(httpx.AsyncByteStream):
        async def __aiter__(self):
            reading.set()
            await asyncio.Future()
            yield b"unreachable"

    async def stream(self, messages, *, max_tokens):
        yield AIMessageChunk(content="마지막 문장")

    audio = httpx.Response(200, stream=Audio())
    elevenlabs.side_effect = [audio]
    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    path = submit(client, voice=True)
    assert reading.wait(3)
    result = client.post(path + "/cancel").json()
    assert result["status"] == "cancelled"
    assert result["summary"]["event_type"] == "task_cancelled"
    assert audio.is_closed
    elevenlabs.assert_awaited_once()
    raw = client.get(path + "/events").text
    assert "task_completed" not in raw and "event: audio" not in raw


def test_cancel_before_v4_responds_stops_the_request_and_queue(monkeypatch, elevenlabs):
    monkeypatch.setattr(voice, "GROUP_WAIT_SECONDS", 30)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def synthesize(request):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    elevenlabs.side_effect = synthesize

    async def scenario():
        emit = Mock()
        output = voice.VoiceOutput(emit, synthesize=True)
        output.feed("첫 문장. 둘. 셋. 넷. 대기 중.")
        await asyncio.wait_for(started.wait(), 3)
        timer = output.timer
        await output.cancel()
        assert timer.cancelled()
        assert cancelled.is_set()
        elevenlabs.assert_awaited_once()
        assert [call.args[0] for call in emit.call_args_list] == ["sentence", "sentence"]

    asyncio.run(scenario())


@pytest.mark.parametrize("tail", [" 끝나지 않은", ""])
def test_token_limit_keeps_complete_speech_without_replay(client, monkeypatch, elevenlabs, tail):
    async def stream(self, messages, *, max_tokens):
        for part in ["첫 문장입니다.", " 둘째 문장입니다.", " 셋째 문장입니다."]:
            yield AIMessageChunk(content=part)
        yield AIMessageChunk(content=tail, response_metadata={"stopReason": "max_tokens"})
        yield AIMessageChunk(
            content="",
            usage_metadata={"input_tokens": 10, "output_tokens": 4096, "total_tokens": 4106},
        )

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    path = submit(client, voice=True)
    raw = client.get(path + "/events").text
    events = parse(raw)
    expected = ["첫 문장입니다.", "둘째 문장입니다. 셋째 문장입니다."]
    assert [d["text"] for name, d in events if name == "sentence"] == expected
    assert [json.loads(c.args[0].content)["text"] for c in elevenlabs.await_args_list] == expected
    assert [d["sentence_id"] for name, d in events if name == "audio_end"] == [1, 2]
    assert "끝나지 않은" not in raw and "task_failed" not in raw
    assert events[-1][1]["status"] == "completed"
    assert (
        events[-1][1]["message"]
        == " ".join(expected) + "\n\n(답변 길이 제한으로 여기까지 표시했어요.)"
    )
    assert client.get(path + "/events").text == raw
    assert elevenlabs.await_count == 2


@pytest.mark.parametrize(
    ("reason", "text"),
    [
        ("max_tokens", ""),
        ("max_tokens", "미완성"),
        ("content_filtered", "미완성"),
        ("guardrail_intervened", "미완성"),
    ],
)
def test_bad_stream_does_not_speak_incomplete_tail(client, monkeypatch, elevenlabs, reason, text):
    async def stream(self, messages, *, max_tokens):
        yield AIMessageChunk(content=text)
        yield AIMessageChunk(content="", response_metadata={"stopReason": reason})

    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())
    raw = client.get(submit(client, voice=True) + "/events").text
    assert "task_failed" in raw and "미완성" not in raw
    if reason == "max_tokens":
        assert "길이 제한으로 첫 문장을 완성하지 못했어요." in raw
    else:
        assert "최종 답변 생성이 중단되었습니다." in raw
    elevenlabs.assert_not_awaited()


@pytest.mark.parametrize("payload", [None, b"", b"\x12"])
def test_missing_key_or_invalid_pcm_stops_only_speech(
    streaming_client, monkeypatch, elevenlabs, payload
):
    if payload is None:
        monkeypatch.delenv("ELEVENLABS_API_KEY")
    else:
        elevenlabs.side_effect = [httpx.Response(200, content=payload)]
    path = submit(streaming_client, voice=True, voice_character="man")
    events = parse(streaming_client.get(path + "/events").text)
    assert [name for name, _ in events if name.startswith("audio")] == ["audio_error"]
    assert events[-1][1]["status"] == "completed"
    assert elevenlabs.await_count == (0 if payload is None else 1)
