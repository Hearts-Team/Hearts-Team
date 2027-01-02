"""외부 연결 없이 두 음성 세션의 PCM 전달, 중단, 불완전한 응답을 확인한다."""

import asyncio
import base64
import json

import pytest

from tools.real_order import voice

KEY = "test-key"
USAGE = {
    "input_tokens": 100,
    "output_tokens": 50,
    "input_token_details": {
        "audio_tokens": 60,
        "text_tokens": 40,
        "cached_tokens_details": {"audio_tokens": 10, "text_tokens": 0},
    },
    "output_token_details": {"audio_tokens": 40, "text_tokens": 10},
}


def encode(text):
    """들은 바이트에서만 말을 복원할 수 있는 시험용 음성. 마지막 조각은 100ms보다 짧다."""
    return text.encode().ljust(voice.MIN_TURN_BYTES + 1_002, b"\0")


def pick(text, options):
    return next((option for option in options if option in text), "못 들음")


class Peer:
    """지시문과 받은 PCM만 보고 답하는 세션."""

    def __init__(self, fault=None, deaf=False, lines=None):
        self.fault = fault
        self.deaf = deaf
        self.lines = lines or {}
        self.events = asyncio.Queue()
        self.sent = []
        self.buffer = b""
        self.heard = []
        self.spoken = []
        self.closed = False
        self.push("session.created")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    def push(self, kind, **fields):
        self.events.put_nowait(json.dumps({"type": kind, **fields}))

    async def recv(self):
        return await self.events.get()

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        kind = event["type"]
        if kind == "session.update":
            self.session = event["session"]
            self.push("session.updated", session=self.session)
        elif kind == "input_audio_buffer.append":
            self.buffer += base64.b64decode(event["audio"])
        elif kind == "input_audio_buffer.commit":
            self.heard.append(self.buffer)
            self.buffer = b""
            self.push("input_audio_buffer.committed")
        elif kind == "response.create":
            self.respond()

    def line(self):
        rules = self.session["instructions"]
        heard = "" if self.deaf or not self.heard else self.heard[-1].rstrip(b"\0").decode()
        turn = len(self.spoken)
        if turn in self.lines:
            return self.lines[turn]
        if "상담원" in rules:
            if turn == 0:
                return f"{pick(heard, voice.PARTS)} 문제군요. {pick(rules, voice.TOPICS)} 상태는요?"
            pack = voice.PACKS[pick(rules, voice.PACKS)]
            return f"{pick(rules, voice.DAYS)}에 {pack}로 포장해 맡겨 주세요."
        if turn == 0:
            return f"{pick(rules, voice.PARTS)}에 문제가 있어요. 반품할 수 있나요?"
        if turn == 1:
            return f"{pick(heard, voice.TOPICS)} 여부는 확인하지 못했어요. 조건은요?"
        return f"{pick(heard, voice.DAYS)}, {pick(heard, voice.PACKS)} 맞죠? 마칠게요."

    def respond(self):
        text = self.line()
        pcm = encode(text)
        self.spoken.append(pcm)
        self.push("response.created", response={"id": "r"})
        if self.fault == "error":
            self.push("error", error={"code": "bad code!", "message": "private-detail"})
            return
        if self.fault == "odd":
            pcm = pcm[:-1]
        if self.fault == "silent":
            pcm = b""
        if self.fault == "zeros":
            pcm = bytes(len(pcm))
        # 샘플 중간에서 나뉜 조각도 그대로 이어야 한다.
        for start in range(0, len(pcm), 4_801):
            delta = base64.b64encode(pcm[start : start + 4_801]).decode()
            self.push("response.output_audio.delta", response_id="r", delta=delta)
        if self.fault != "unfinished":
            self.push("response.output_audio.done", response_id="r")
        if self.fault != "no_transcript":
            self.push(
                "response.output_audio_transcript.done",
                response_id="other" if self.fault == "wrong_transcript" else "r",
                transcript={"text": text} if self.fault == "bad_transcript" else text,
            )
        response = {
            "id": "other" if self.fault == "mismatch" else "r",
            "status": "incomplete" if self.fault == "incomplete" else "completed",
        }
        if self.fault != "missing_usage":
            response["usage"] = None if self.fault == "usage" else USAGE
        self.push("response.done", response=response)


@pytest.fixture
def call(monkeypatch):
    """peers의 순서는 연결 순서인 Iris, 상대 AI다."""
    monkeypatch.setattr(voice, "_used", False)

    def start(peers, on_audio):
        waiting = iter(peers)
        opened = []

        def connect(url, **options):
            opened.append((url, options))
            return next(waiting)

        monkeypatch.setattr(voice, "connect", connect)
        return voice.converse(on_audio, api_key=KEY), opened

    return start


async def ignore(speaker, pcm):
    pass


def test_only_pcm_crosses_and_both_sides_answer_what_they_heard(call):
    async def scenario():
        hearts, ai = Peer(), Peer()
        played = []

        async def on_audio(speaker, pcm):
            played.append((speaker, pcm))

        running, opened = call((hearts, ai), on_audio)
        return hearts, ai, played, opened, await running

    hearts, ai, played, opened, result = asyncio.run(scenario())

    assert ai.heard == hearts.spoken and len(ai.heard) == 3
    assert hearts.heard == ai.spoken and len(hearts.heard) == 2
    for name, peer in (("hearts", hearts), ("ai", ai)):
        assert b"".join(pcm for speaker, pcm in played if speaker == name) == b"".join(peer.spoken)
    assert all(0 < len(pcm) <= voice.CHUNK_BYTES and len(pcm) % 2 == 0 for _, pcm in played)
    order = [name for i, (name, _) in enumerate(played) if i == 0 or played[i - 1][0] != name]
    assert order == ["hearts", "ai", "hearts", "ai", "hearts"]

    # 상대만 아는 값은 지시문에도, 글로 보낸 이벤트에도 없다.
    given = hearts.session["instructions"]
    assert "Iris" in given and "Iris" in result.summary
    assert "Hearts" not in given + result.summary
    assert not any(word in given for word in (*voice.TOPICS, *voice.DAYS, *voice.PACKS))
    assert not any(word in ai.session["instructions"] for word in voice.PARTS)
    for peer in (hearts, ai):
        assert peer.session["tools"] == [] and peer.session["tool_choice"] == "none"
        for event in peer.sent[1:]:
            assert event.keys() <= {"type", "audio"}
        assert peer.closed

    for url, options in opened:
        assert url.startswith("wss://api.openai.com/") and KEY not in url
        assert options["proxy"] is None and options["host"] == "api.openai.com"
        assert not options["logger"].isEnabledFor(10)

    assert result.turns == 5 and result.responsive
    assert result.cost_usd == pytest.approx(5 * 0.004564)
    assert pick(ai.session["instructions"], voice.DAYS) in result.summary
    assert pick(ai.session["instructions"], voice.PACKS) in result.summary


@pytest.mark.parametrize(
    ("hearts_lines", "ai_lines", "confirmed"),
    [
        ({0: "겉옷에 문제가 있어요."}, {0: "단추 문제군요. 세탁하셨나요?"}, {"월요일", "상자"}),
        ({1: "세탁 여부는 몰라요. 조건은요?"}, {0: "단추 문제군요. 상태는요?"}, {"월요일", "상자"}),
        ({2: "월요일에 상자로 맡길게요."}, {1: "상자로 포장하세요."}, {"상자"}),
        ({2: "월요일에 상자로 맡길게요."}, {1: "월요일에 맡기세요."}, {"월요일"}),
        ({2: "월요일에 상자로 맡길게요."}, {1: "잘 모르겠어요."}, set()),
        ({2: "월요일에 상자로 맡길게요."}, {1: "월요일이나 화요일에 상자로요."}, {"상자"}),
        ({2: "월요일에 상자나 비닐로요?"}, {}, {"월요일"}),
    ],
)
def test_guesses_and_ambiguous_turns_are_not_hearing_evidence(
    call, monkeypatch, hearts_lines, ai_lines, confirmed
):
    # 정답은 단추, 세탁, 월요일, 상자다. 들리지 않은 값도 답변에서 맞힐 수 있다.
    monkeypatch.setattr(voice.secrets, "choice", lambda options: options[0])

    async def scenario():
        peers = Peer(lines=hearts_lines), Peer(lines=ai_lines)
        running, _ = call(peers, ignore)
        return await running

    result = asyncio.run(scenario())

    assert result.turns == 5 and not result.responsive
    assert "확인하지 못했어요" in result.summary
    assert {word for word in (*voice.DAYS, *voice.PACKS) if word in result.summary} == confirmed


@pytest.mark.parametrize("deaf", ["hearts", "ai"])
def test_unheard_audio_is_not_reported_as_responsive(call, deaf):
    async def scenario():
        running, _ = call((Peer(deaf=deaf == "hearts"), Peer(deaf=deaf == "ai")), ignore)
        return await running

    result = asyncio.run(scenario())

    assert result.turns == 5 and not result.responsive
    assert "확인하지 못했어요" in result.summary


def test_listing_every_option_is_not_evidence_of_hearing():
    assert voice._named("월요일이나 화요일이요", voice.DAYS) is None
    assert voice._named("종이 상자로 포장할게요", voice.PACKS) == "상자"


@pytest.mark.parametrize(
    "fault",
    [
        "incomplete",
        "odd",
        "silent",
        "zeros",
        "unfinished",
        "no_transcript",
        "bad_transcript",
        "wrong_transcript",
        "usage",
        "missing_usage",
        "mismatch",
        "error",
    ],
)
def test_broken_reply_fails_without_reaching_the_listener(call, caplog, fault):
    async def scenario():
        hearts, ai = Peer(), Peer(fault=fault)
        running, _ = call((hearts, ai), ignore)
        with pytest.raises(voice.VoiceError) as failure:
            await running
        return hearts, ai, failure.value

    hearts, ai, error = asyncio.run(scenario())

    assert hearts.heard == [] and len(hearts.spoken) == 1
    assert hearts.closed and ai.closed
    assert 0.004564 < error.cost_usd <= voice.MAX_COST_USD
    if fault in {"usage", "missing_usage", "error"}:
        # 첫 발화의 실비에 더해 사용량을 모르는 응답의 예약 비용도 남겨야 한다.
        assert error.cost_usd > 2 * 0.004564
    assert error.__context__ is None
    assert "private-detail" not in f"{error}{caplog.text}" and KEY not in caplog.text


def test_playback_failure_is_sanitized_and_closes_both(call, caplog):
    async def broken(speaker, pcm):
        raise ValueError("private-detail")

    async def scenario():
        peers = Peer(), Peer()
        running, _ = call(peers, broken)
        with pytest.raises(RuntimeError) as failure:
            await running
        return peers, failure.value

    peers, error = asyncio.run(scenario())

    assert all(peer.closed for peer in peers)
    assert "private-detail" not in f"{error}{caplog.text}"


def test_stop_propagates_and_closes_both(call):
    async def scenario():
        peers = Peer(), Peer()
        playing = asyncio.Event()

        async def on_audio(speaker, pcm):
            playing.set()
            await asyncio.Event().wait()

        running, _ = call(peers, on_audio)
        task = asyncio.create_task(running)
        await playing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return peers

    hearts, ai = asyncio.run(scenario())

    assert hearts.closed and ai.closed
    assert ai.heard == [] and ai.spoken == []


def test_stalled_reply_times_out(call, monkeypatch):
    monkeypatch.setattr(voice, "TURN_SECONDS", 0.05)

    async def scenario():
        peers = Peer(), Peer()
        peers[0].respond = lambda: None
        running, _ = call(peers, ignore)
        with pytest.raises(voice.VoiceError):
            await running
        return peers

    assert all(peer.closed for peer in asyncio.run(scenario()))


def test_budget_stops_before_requesting_a_reply(call, monkeypatch):
    monkeypatch.setattr(voice, "MAX_COST_USD", 0.01)

    async def scenario():
        peers = Peer(), Peer()
        running, _ = call(peers, ignore)
        with pytest.raises(voice.VoiceError) as failure:
            await running
        return peers, failure.value

    peers, error = asyncio.run(scenario())

    assert error.cost_usd == 0
    assert all(peer.spoken == [] and peer.closed for peer in peers)


def test_failed_call_is_not_retried_in_the_same_process(call):
    async def scenario():
        running, _ = call((Peer(fault="error"), Peer()), ignore)
        with pytest.raises(voice.VoiceError):
            await running
        again, opened = call((Peer(), Peer()), ignore)
        with pytest.raises(RuntimeError):
            await again
        return opened

    assert asyncio.run(scenario()) == []
