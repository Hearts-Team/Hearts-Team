"""실제 AWS나 ElevenLabs 호출 없이 음성 요청, 스트림 경계와 실행 순서를 검증한다."""

import asyncio
import base64
import json
from threading import Event
from unittest.mock import Mock

import boto3
import httpx
import pytest
from langchain_core.messages import AIMessageChunk

from app.interaction import voice
from app.runtime import runs
from app.runtime.demo import DemoModel

from .run_helpers import new_scope


def use_stream(monkeypatch, stream):
    monkeypatch.setattr(DemoModel, "astream", stream)
    monkeypatch.setattr(runs, "build_model", lambda _: DemoModel())


def stream_chunks(monkeypatch, *chunks):
    async def stream(self, messages, *, max_tokens):
        for chunk in chunks:
            yield AIMessageChunk(content=chunk) if isinstance(chunk, str) else chunk

    use_stream(monkeypatch, stream)


@pytest.fixture
def streaming_client(client, monkeypatch):
    stream_chunks(monkeypatch, "첫 문장입니다.", " 다음 문장입니다.")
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
    for options in [{}, {"voice": True, "voice_character": "man"}]:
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
    for params in [{"voice": False}, {"voice_character": "man"}]:
        events = parse(client.get(submit(client, **params) + "/events").text)
        assert all(name == "trace" for name, _ in events[:-1])
        assert events[-1][1]["summary"]["model_calls"] == 2
    elevenlabs.assert_not_awaited()


@pytest.mark.parametrize(
    ("prompt", "sentences", "audio_error"),
    [
        ("안녕하세요!", ["안녕하세요!", "무엇을 도와드릴까요?"], False),
        ("10 - 13", ["-3"], False),
        ("감사합니다.", ["천만에요!"], True),
    ],
)
def test_automatic_voice_speaks_local_answer_once(
    api, monkeypatch, elevenlabs, prompt, sentences, audio_error
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    if audio_error:
        elevenlabs.side_effect = [httpx.Response(403, text="private-error")]

    async def scenario():
        run = runs.Run(prompt, "openai", new_scope(), voice=True, voice_character="man")
        assert run.worker is not None
        await run.worker
        events = parse("".join([frame async for frame in run.stream(0)]))
        assert events[-1][0] == "result"
        result = events[-1][1]
        assert result["status"] == "completed" and result["message"] == " ".join(sentences)
        assert result["summary"]["model_calls"] == 0 and not api[0]
        assert [d["text"] for name, d in events if name == "sentence"] == sentences
        audio = [(name, d["sentence_id"]) for name, d in events if name.startswith("audio")]
        expected = [
            (name, i) for i in range(1, len(sentences) + 1) for name in ("audio", "audio_end")
        ]
        assert audio == ([("audio_error", 1)] if audio_error else expected)
        assert parse("".join([frame async for frame in run.stream(1)])) == events[1:]
        for sent, text in zip(elevenlabs.await_args_list, sentences, strict=True):
            request = sent.args[0]
            assert request.url.path.endswith(f"/{voice.VOICE_IDS['man']}/stream")
            assert json.loads(request.content)["text"] == text

    asyncio.run(scenario())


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

    use_stream(monkeypatch, stream)

    async def scenario():
        run = runs.Run("질문", "bedrock", new_scope(), voice=True)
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

    monkeypatch.setenv("ELEVENLABS_MODEL_ID", "eleven_v4_turbo")
    voice_id = "uyVNoMrnUku1dZyVEXwD"
    stream_chunks(monkeypatch, *parts)
    path = submit(client, voice=True)
    raw = client.get(path + "/events").text
    events = parse(raw)
    expected = ["세 가지예요.", "1. 우산을 챙겨요. 2. 편한 신발을 신어요. 3. 물도 챙겨요."]
    assert [d["text"] for name, d in events if name == "sentence"] == expected
    for call, text in zip(elevenlabs.await_args_list, expected, strict=True):
        request = call.args[0]
        assert request.method == "POST"
        assert str(request.url) == (
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format=pcm_16000"
        )
        assert request.headers["xi-api-key"] == "test-only"
        assert json.loads(request.content) == {"model_id": "eleven_v4", "text": text}
    assert "test-only" not in raw and voice_id not in raw
    for event in ("sentence", "audio", "audio_end"):
        assert [d["sentence_id"] for name, d in events if name == event] == [1, 2]
    assert events[-1][1]["message"] == "".join(parts)


@pytest.mark.parametrize(
    ("steps", "last"),
    [
        ([("수치는 ", []), ("3", []), (".", []), ("", []), ("14예요.", ["수치는 3.14예요."])], []),
        ([("값 3.", []), ("”）", []), (" 끝!", ["값 3.”） 끝!"])], []),
        ([("값 3.", []), ("!”)다음", ["값 3.!”)"])], ["다음"]),
        ([("첫.", ["첫."]), ("?!", []), (" 둘…」셋。", ["둘…」", "셋。"])], []),
        ([("a.b?!X", []), ("Y\r\n  다음", ["a.b?!XY"]), ("\n", ["다음"])], []),
        ([(" 1", []), (".", []), ("\n", []), (" 항목.", ["1.\n 항목."])], []),
        ([("12.", []), ("항목! 1", ["12.항목!"]), ("23. 끝.", ["123. 끝."])], []),
        (
            [("1.", []), ("\n", []), ("\r\n", []), (" \n", []), ("항목.", ["1.\n\r\n \n항목."])],
            [],
        ),
        ([("1.\n", []), ("\n", []), (".", ["1.\n\n."]), ("\n", [])], []),
        ([("1.\n", []), (" ", []), ("항", []), ("\n", ["1.\n 항"]), ("2.\n", [])], ["2."]),
        ([("a!!!”X", []), ("?!", ["a!!!”X?!"]), ("!!X", []), ("\n", ["!!X"])], []),
        ([("1234", []), (".", []), (" 다음", ["1234."])], ["다음"]),
        ([("끝은 7", []), (".", [])], ["끝은 7."]),
    ],
)
def test_sentence_events_at_chunk_boundaries(steps, last):
    events = []
    output = voice.VoiceOutput(lambda name, **data: events.append((name, data)), synthesize=False)
    expected = []
    for chunk, sentences in steps:
        output.feed(chunk)
        expected.extend(sentences)
        assert events == [
            ("sentence", {"sentence_id": index, "text": text})
            for index, text in enumerate(expected, 1)
        ]
    asyncio.run(output.finish())
    assert [data["text"] for _, data in events] == expected + last


@pytest.mark.parametrize("tail", [(" 3", "."), (" 1.", "\n", "\n", " 미완"), (" a?!X", "  ", "끝")])
def test_discard_incomplete_removes_exact_fragmented_tail(tail):
    emit = Mock()
    output = voice.VoiceOutput(emit, synthesize=False)
    output.feed("완료.")
    for chunk in tail:
        output.feed(chunk)
    assert output.discard_incomplete("완료." + "".join(tail)) == "완료."
    asyncio.run(output.finish())
    emit.assert_called_once_with("sentence", sentence_id=1, text="완료.")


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


def test_speech_does_not_reuse_another_runs_key_or_cookies(monkeypatch, elevenlabs):
    elevenlabs.side_effect = [
        httpx.Response(200, content=b"\x11\x22", headers={"Set-Cookie": "old=1; Path=/"}),
        httpx.Response(200, content=b"\x33\x44"),
    ]

    async def scenario():
        for key in ("first", "second", ""):
            monkeypatch.setenv("ELEVENLABS_API_KEY", key)
            emit = Mock()
            output = voice.VoiceOutput(emit, synthesize=True)
            output.feed("안녕하세요.")
            await output.finish()
            emit.assert_called_with("audio_end" if key else "audio_error", sentence_id=1)

    asyncio.run(scenario())
    first, second = (call.args[0] for call in elevenlabs.await_args_list)
    assert first.headers["xi-api-key"] == "first"
    assert second.headers["xi-api-key"] == "second"
    assert "cookie" not in second.headers


def test_v4_failure_keeps_text_and_replays_without_new_requests(
    client, monkeypatch, elevenlabs, caplog, run_logs
):
    stream_chunks(monkeypatch, "수치는 3.", "14입니다. 괜찮나요?", "\n마지막 줄")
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

    use_stream(monkeypatch, stream)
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

    audio = httpx.Response(200, stream=Audio())
    elevenlabs.side_effect = [audio]
    stream_chunks(monkeypatch, "마지막 문장")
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


@pytest.mark.parametrize("reason", ["max_tokens", "content_filtered"])
def test_bad_stream_does_not_speak_incomplete_tail(client, monkeypatch, elevenlabs, reason):
    stream_chunks(
        monkeypatch, "미완성", AIMessageChunk(content="", response_metadata={"stopReason": reason})
    )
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
