"""실제 음성·음성 합성 없이 구간 판정만 검사한다. PCM은 무음 또는 일정한 DC 값이다."""

import base64

import pytest

from app.runtime.live_speech import SpeechGate


def audio(start, end, level=500):
    pcm = level.to_bytes(2, "little", signed=True) * (24 * (end - start))
    return {
        "type": "session.output_audio.delta",
        "start_ms": start,
        "end_ms": end,
        "delta": base64.b64encode(pcm).decode("ascii"),
    }


def transcript(start, end, text):
    return {
        "type": "session.output_transcript.delta",
        "start_ms": start,
        "end_ms": end,
        "delta": text,
    }


def test_waits_for_late_split_text_and_releases_original_pcm_once():
    gate = SpeechGate()
    voice = audio(1000, 1200)
    first = transcript(1000, 1100, "안녕")
    assert not gate.feed(voice, 0)
    assert not gate.feed(voice, 0.1)
    assert not gate.feed(first, 0.2)
    assert not gate.feed(first, 0.3)
    assert not gate.feed({}, 0.5)
    last = transcript(1100, 1200, "하세요! 오늘 기분은 어때요?")
    assert gate.feed(last, 0.75) == [
        {
            "type": "speech",
            "text": "안녕하세요! 오늘 기분은 어때요?",
            "pcm": voice["delta"],
            "hold_ms": 750,
        }
    ]
    assert not gate.feed(last, 0.8)
    assert not gate.feed(voice, 0.9)
    assert not gate.feed({}, 3)


def test_approximate_caption_edges_only_release_the_covered_portion_after_a_pause():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 400), 0)
    assert not gate.feed(transcript(40, 360, "안녕하세요."), 0.2)
    [speech] = gate.feed(audio(400, 800, 0), 0.8)
    assert speech["type"] == "speech"
    assert speech["pcm"] == audio(40, 360)["delta"]


def test_spacing_and_punctuation_deltas_do_not_discard_a_complete_reply():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 400), 0)
    for start, end, text in [
        (0, 180, "네,"),
        (180, 220, " "),
        (220, 400, "좋아요"),
        (400, 400, "."),
    ]:
        assert not gate.feed(transcript(start, end, text), 0.1)
    [speech] = gate.feed(audio(400, 800, 0), 0.8)
    assert speech["type"] == "speech"
    assert speech["text"] == "네, 좋아요."


def test_incomplete_text_and_false_claims_still_block_with_approximate_timing():
    for text in ("플레이리스트를", "음악을 틀었어요.", " "):
        gate = SpeechGate()
        assert not gate.feed(audio(0, 400), 0)
        assert not gate.feed(transcript(40, 360, text), 0.2)
        assert gate.feed(audio(400, 800, 0), 0.8) + gate.feed({}, 2) == [{"type": "blocked"}]


def test_quiet_stream_is_not_speech_and_a_short_pause_preserves_original_samples():
    gate = SpeechGate()
    for i in range(20):
        assert not gate.feed(audio(i * 100, (i + 1) * 100, level=0), i / 10)
    first, pause, second = audio(2000, 2100, -900), audio(2100, 2180, 2), audio(2180, 2300)
    assert not gate.feed(transcript(2000, 2100, "네, "), 2)
    assert not gate.feed(transcript(2180, 2300, "잘 들려요."), 2.1)
    assert not gate.feed(first, 2.2)
    assert not gate.feed(pause, 2.3)
    assert not gate.feed(second, 2.4)
    [speech] = gate.feed(audio(2300, 2700, level=0), 2.8)
    assert speech["text"] == "네, 잘 들려요."
    assert speech["pcm"] == first["delta"] + pause["delta"] + second["delta"]
    assert not gate.feed({}, 4)


@pytest.mark.parametrize(
    "claim",
    [
        "음악을 틀었어요.",
        "네, 다 됐습니다.",
        "재 생 중이에요!",
        "플레이리스트 변경 완료예요.",
        "메시지 보냈어요.",
        "멈췄어요.",
        "예약이 잡혀 있어요.",
        "다 돼 있어요.",
        "음악이 들리시죠?",
        "안녕하세요! Done.",
        "전\u200b송했어요.",
        "지금 음악을",
        "...",
    ],
)
def test_never_releases_an_unverified_claim_or_ambiguous_fragment(claim):
    gate = SpeechGate()
    split = len(claim) // 2
    assert not gate.feed(audio(0, 200), 0)
    assert not gate.feed(transcript(0, 100, claim[:split]), 0.1)
    assert not gate.feed(transcript(100, 200, claim[split:]), 0.2)
    assert gate.feed({}, 0.6) + gate.feed({}, 2) == [{"type": "blocked"}]


@pytest.mark.parametrize(
    "parts",
    [[], [(0, 199)], [(1, 200)], [(0, 50), (100, 200)], [(200, 400)]],
)
def test_no_partial_coverage_or_late_resurrection(parts):
    gate = SpeechGate()
    assert not gate.feed(audio(0, 200), 0)
    for start, end in parts:
        assert not gate.feed(transcript(start, end, "반가워요."), 0.1)
    assert not gate.feed({}, 0.5)
    assert gate.feed(transcript(0, 200, "반가워요."), 1.6) == [{"type": "blocked"}]
    assert not gate.feed(audio(0, 200), 1.7)
    assert not gate.feed({}, 2)


def test_expiry_without_a_transcript_is_once_only_and_does_not_poison_fresh_audio():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 200), 0)
    assert gate.feed({}, 2) == [{"type": "blocked"}]
    assert not gate.feed(transcript(0, 200, "안녕하세요."), 2.1)
    assert not gate.feed(transcript(1000, 1200, "반가워요!"), 2.2)
    assert not gate.feed(audio(1000, 1200), 2.3)
    [speech] = gate.feed({}, 2.7)
    assert speech["text"] == "반가워요!"


def test_excess_text_without_audio_cannot_approve_a_later_replay():
    gate = SpeechGate()
    events = []
    for i in range(130):
        events.extend(gate.feed(transcript(i, i + 1, "네"), 0))
    assert events == [{"type": "blocked"}]
    assert not gate.feed(audio(0, 100), 0.1)
    assert not gate.feed({}, 1)


def test_ambiguous_duplicate_discards_previously_safe_transcript():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 100), 0)
    assert not gate.feed(transcript(0, 100, "안녕하세요."), 0.1)
    assert gate.feed(transcript(0, 100, "틀었어요."), 0.2) == [{"type": "blocked"}]
    assert not gate.feed({}, 1)


def test_out_of_order_delivery_does_not_approve_the_wrong_segment():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 120), 0)
    assert not gate.feed(audio(600, 700, -600), 0.6)
    assert not gate.feed(transcript(600, 700, "뭐가 궁금하세요?"), 0.7)
    [blocked, speech] = gate.feed(transcript(0, 120, "해냈습니다!"), 1.1)
    assert blocked == {"type": "blocked"}
    assert speech["text"] == "뭐가 궁금하세요?"
    assert speech["pcm"] == audio(600, 700, -600)["delta"]


def test_interrupt_also_drops_late_text_replay_and_continuation_until_pause():
    gate = SpeechGate()
    assert not gate.feed(audio(0, 100), 0)
    gate.interrupt()
    assert not gate.feed(transcript(0, 100, "안녕하세요."), 0.1)
    assert not gate.feed(audio(0, 100), 0.2)
    assert not gate.feed(audio(100, 300), 0.3)
    assert not gate.feed(transcript(100, 300, "반가워요."), 0.4)
    assert not gate.feed({}, 1)
    assert not gate.feed(audio(1000, 1100), 1.1)
    assert not gate.feed(transcript(1000, 1100, "다시 말씀해 주세요."), 1.2)
    [fresh] = gate.feed({}, 1.6)
    assert fresh["text"] == "다시 말씀해 주세요."


@pytest.mark.parametrize(
    "bad",
    [
        {"start_ms": True},
        {"end_ms": None},
        {"end_ms": 0},
        {"delta": "!" * 6400},
        {"delta": "AAAA"},
    ],
)
def test_invalid_sideband_data_is_never_sent_to_the_player(bad):
    gate = SpeechGate()
    assert not gate.feed(transcript(0, 100, "안녕하세요."), 0)
    assert gate.feed(audio(0, 100) | bad, 0.1) == [{"type": "blocked"}]
    assert not gate.feed({}, 1)


def test_long_unbroken_audio_is_dropped_not_cut_into_approvable_pieces():
    gate = SpeechGate()
    events = []
    for i in range(80):
        events.extend(gate.feed(audio(i * 100, i * 100 + 100), i / 10))
    events.extend(gate.feed(transcript(7000, 8000, "반가워요."), 8))
    events.extend(gate.feed({}, 9))
    assert events == [{"type": "blocked"}]
