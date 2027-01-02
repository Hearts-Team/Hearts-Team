"""Synthetic transcript. Real SDK serialization, authenticated routes and PostgreSQL transactions."""

import asyncio
import json
import os
from time import time
from uuid import uuid4

import pytest

from app.core import gateway
from app.core.developer_keys import issue
from app.interaction import ai_consent
from app.memory.extraction import Judgement
from app.memory.match import (
    END_QUESTION,
    Candidate,
    Composition,
    Draft,
    blocked,
    closing_turn,
    focus,
    grounded,
    opening,
    script,
)
from app.memory.match_store import Match, MatchStore
from app.memory.store import MemoryStore
from app.playground import scope_for
from app.runtime import match, match_voice
from app.runtime.match_voice import Interview, initial_input

from .api_helpers import shared_client
from .test_live_voice import offer
from .test_live_voice import transport as transport

PATH = "/api/runs/match"
ANSWER = "수채화가 좋아요. 설명은 짧게 해주세요."


def test_one_failed_extraction_skips_only_its_answer(monkeypatch):
    async def scenario():
        state = Match(
            request_id=uuid4(), agent="moonhalo", language="ko", mode="voice", deadline=time() + 300
        )
        talk = Interview(None, state, None)
        draft = Draft(segments=[{"text": "둘째 답"}])
        results = iter([TimeoutError(), draft, TimeoutError(), TimeoutError()])
        saved = []

        async def compose(*args, **kwargs):
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result, ""

        async def update(**kwargs):
            saved.append(talk.state.draft)

        monkeypatch.setattr(match_voice, "compose", compose)
        monkeypatch.setattr(talk, "update", update)
        for answer in ("첫 답", "둘째 답", "셋째 답", "넷째 답"):
            talk.turns.put_nowait(("질문", answer))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(talk.prepare(), 2)
        assert saved == [draft] and state.draft == draft
        assert talk.turns.empty()

    asyncio.run(scenario())


def candidate(quote="수채화", topic="interest", before="요즘 ", **changes):
    values = dict(
        quote=quote,
        text=quote,
        topic=topic,
        before=before,
        source=0,
        about_user=True,
        sensitive=False,
    )
    return Candidate(**(values | changes))


def composition(*facts):
    return Composition(
        facts=list(facts), removed=[], response="주로 어디에서 그리세요?", ending=" 듣고 싶어요."
    )


def test_only_exact_non_sensitive_user_evidence():
    raw = composition(
        candidate(),
        candidate("그림", source=1),
        candidate("예약"),
        candidate("짧게", sensitive=True),
        candidate("설명", about_user=False),
        candidate("좋아요", text="싫어요"),
    )
    draft = grounded(Draft(), "예약할까요?", ANSWER, raw)
    assert [fact.text for fact in draft.facts] == ["수채화"]
    assert grounded(draft, "", "", composition(candidate(source=1))) == draft
    assert blocked("인증번호 123456")
    assert not blocked(ANSWER)


def test_five_minute_pacing_and_existing_deadlines():
    assert match.SUPPORT == {"version": 1, "seconds": 300, "voice": True}
    assert "5분" in script("moonhalo", "ko", 300)
    for left, topic in [
        (300, "호칭"),
        (240, "번거로운"),
        (165, "선택 기준"),
        (90, "답변 방식"),
        (30, "마무리"),
    ]:
        assert topic in focus(left)
    old = dict(request_id=uuid4(), agent="moonhalo", language="ko", mode="text", deadline=1600)
    state = Match.restore(old)
    assert state.remaining(1120) == 180
    assert Match.restore(state.model_dump()).deadline == 1300
    assert state.remaining(1300) == 0


@pytest.mark.parametrize(
    "answer",
    [
        "더 이상 할 얘기가 없고 여기서 끝내고 싶어.",
        "여기까지",
        "이제 그만할게요",
        "오늘은 여기까지 하자!",
        "여기서 대화를 끝내 주세요",
        "온보딩 그만하고 싶어요",
        "Let’s stop here.",
        "Please end this call.",
        "I want to end this conversation now.",
        "I have nothing more to say, let's stop here.",
    ],
)
def test_direct_request_finishes_without_waiting_for_the_model(answer):
    assert closing_turn("다음에 뭘 맡기고 싶으세요?", answer) == "finish"


@pytest.mark.parametrize(
    "answer",
    [
        "없어요",
        "네",
        "모르겠어요",
        "취미 얘기는 여기까지",
        "그 얘기만 그만해요",
        "일을 일찍 끝내고 싶어",
        "여기서 끝내고 싶지 않아요",
        "그만하고 싶은 건 아니야",
        "친구가 여기까지 하자고 했어요",
        "더 할 말은 없지만 계속 물어봐",
        "I don't want to stop",
        "I want to finish my book",
        "No",
        "yes",
    ],
)
def test_topic_change_negation_and_short_answers_do_not_finish(answer):
    assert closing_turn("다른 취미가 있나요?", answer) == "continue"


def test_only_the_closing_question_accepts_a_short_yes():
    assert closing_turn("", "더 할 말이 없어요.") == "confirm"
    assert closing_turn(END_QUESTION["ko"], "네.") == "finish"
    assert closing_turn("알겠어요. 그럼, 첫 대화는 여기서 마칠까요?", "네.") == "finish"
    assert closing_turn("여기서 마칠까요? 아님 더 얘기할까요?", "네") == "continue"
    assert closing_turn(END_QUESTION["en"], "Yes!") == "finish"
    assert closing_turn(END_QUESTION["ko"], "네, 근데 더 얘기할게요.") == "continue"
    assert closing_turn(END_QUESTION["ko"], "아니요") == "continue"


def test_greeting_uses_selected_language_and_resume_keeps_evidence_unprivileged():
    state = Match(
        request_id=uuid4(), agent="moonhalo", language="en", mode="voice", deadline=time() + 300
    )
    (greeting,) = initial_input(state)
    assert greeting["role"] == "developer"
    assert "Moon Halo" in greeting["content"][0]["text"]
    state.draft = grounded(Draft(), "", ANSWER, composition(candidate()))
    user, resume = initial_input(state)
    assert user == {"role": "user", "content": [{"type": "input_text", "text": "수채화"}]}
    assert resume["role"] == "developer"
    assert "Resume" in resume["content"][0]["text"]
    assert "수채화" not in resume["content"][0]["text"]
    assert "Moon Halo" not in resume["content"][0]["text"]
    state.deadline = time() + 25
    assert focus(25) in initial_input(state)[-1]["content"][0]["text"]
    state.assistant = END_QUESTION["en"]
    assert END_QUESTION["en"] in initial_input(state)[-1]["content"][0]["text"]


def test_names_alone_and_fragment_boundaries():
    state = Match(request_id=uuid4(), agent="dawnmist", language="ko", mode="voice", deadline=300)
    interview = Interview(None, state, None)
    interview.caption("assistant", "어떤 ")
    interview.caption("assistant", "취미요?")
    interview.caption("user", "수채")
    interview.caption("user", "화요")
    interview.caption("assistant", "다음 질문")
    assert interview.turns.get_nowait() == ("어떤 취미요?", "수채화요")
    assert state.remaining(299.1) == 1
    state.draft = grounded(Draft(), "", "별", composition(candidate("별", "name")))
    state.finish()
    assert state.status == "declined"
    assert not state.draft.facts


@pytest.fixture
def service(monkeypatch, proxy, engine):
    database = os.getenv("HEARTS_TEST_DATABASE_URL")
    if not database:
        pytest.skip("requires isolated PostgreSQL")
    monkeypatch.setenv("RUNTIME_DATABASE_URL", database)
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_MATCH_USER_ID", "all")
    monkeypatch.setenv("HEARTS_MATCH_OPENAI_API_KEY", "synthetic")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    owner = "m" + uuid4().hex[:12]
    key = issue(engine, owner).api_key

    async def structured(*, schema, **kwargs):
        if schema == Judgement:
            return Judgement(about_user=True, sensitive=False)
        assert schema == Composition
        return composition(candidate(), candidate("짧게", "communication", "가 좋고 설명은 "))

    monkeypatch.setattr(gateway, "structured", structured)
    with shared_client(proxy) as client:
        assert client.get(PATH).status_code == 401
        assert client.get(PATH + "/capabilities").json()["seconds"] == 300
        client.headers.update({"X-API-Key": key, "X-Hearts-Platform": "ios"})
        scope = scope_for("api", owner)
        yield client, scope


def start(client, mode, agent="tangerine"):
    body = dict(request_id=str(uuid4()), agent=agent, mode=mode, consent=True)
    assert client.post(PATH, json=body | {"consent": False}).status_code == 403
    result = client.post(PATH, json=body).raise_for_status().json()
    assert 299 <= result["seconds_left"] <= 300
    assert client.post(PATH, json=body).json()["id"] == result["id"]
    return PATH + "/" + result["id"]


def stored(client, scope, *, expire=False):
    async def read():
        store = MatchStore(MemoryStore(client.app_state["storage"].store, scope))
        async with store.locked() as (conn, state):
            if expire:
                state.deadline = time() - 2
                await store.save(conn, state)
            return state

    return client.portal.call(read)


@pytest.mark.runtime_db
def test_early_finish_replays_verdict_without_saving_or_reopening(service, monkeypatch):
    client, scope = service
    base = start(client, "text")

    def send(text, request_id=None):
        body = {"text": text, "request_id": request_id or str(uuid4())}
        lines = client.post(base + "/messages", json=body).raise_for_status().iter_lines()
        return [json.loads(row) for row in lines]

    send(ANSWER)
    first = stored(client, scope)
    assert send("할 얘기가 없네요.")[-2]["text"] == END_QUESTION["ko"]
    assert stored(client, scope).draft == first.draft
    assert send("아니요. 계속할게요.")[-2]["type"] == "assistant"
    assert send("네")[-2]["type"] == "assistant"
    before = stored(client, scope)
    assert before.draft.facts == first.draft.facts
    assert send("더 이상 할 말이 없어요.")[-2]["text"] == END_QUESTION["ko"]
    monkeypatch.setattr(
        gateway, "structured", lambda **kw: pytest.fail("control turn reached model")
    )
    request_id = str(uuid4())
    events = send("네", request_id)
    assert events == send("네", request_id)
    assert events[0] == {"type": "clock", "seconds_left": 0}
    assert events[-2]["type"] == "verdict" and events[-2]["together"]
    assert not any(e["type"] == "assistant" for e in events)
    assert stored(client, scope).draft == before.draft
    assert client.get(PATH).json()["status"] == "decide"
    assert not client.get("/api/runs/memory").json()["items"]
    client.post(base + "/decision", json={"together": True}).raise_for_status()
    assert client.get(base + "/review").json()["segments"] == before.draft.segments


@pytest.mark.runtime_db
def test_stop_before_the_first_answer_is_not_a_memory_or_a_retry(service):
    client, scope = service
    base = start(client, "text")
    body = {"text": "여기서 끝내고 싶어요", "request_id": str(uuid4())}
    for _ in range(2):
        result = client.post(base + "/messages", json=body).raise_for_status()
        assert not json.loads(list(result.iter_lines())[-2])["together"]
    assert client.get(PATH).json()["status"] == "declined"
    assert not stored(client, scope).draft.facts
    assert not client.get("/api/runs/memory").json()["items"]


@pytest.mark.runtime_db
@pytest.mark.parametrize("confirm", [False, True])
def test_voice_stop_waits_for_whole_turn_and_drains_previous_answers(service, transport, confirm):
    client, scope = service
    base = start(client, "voice")
    transport.emit("session.started")
    transport.emit("session.input_transcript.delta", delta="여기서 끝내")
    transport.emit("session.input_transcript.delta", delta="고 싶지 않아요.")
    transport.emit("session.output_transcript.delta", delta="관심사는요?")
    transport.emit("session.input_transcript.delta", delta=ANSWER)
    transport.emit("session.output_transcript.delta", delta="또 궁금한 게 있나요?")
    if confirm:
        transport.emit("session.input_transcript.delta", delta="더 할 말이 없어요.")
        transport.emit("session.output_transcript.delta", delta=END_QUESTION["ko"])
        transport.emit("session.input_transcript.delta", delta="네.")
    else:
        transport.emit("session.input_transcript.delta", delta="여기서 ")
        transport.emit("session.input_transcript.delta", delta="끝내고 싶어요.")
    transport.emit("session.output_transcript.delta", delta="다음 질문")
    transport.emit("session.closed", reason="remote_hangup")
    lines = client.post(base + "/voice", json=offer()).raise_for_status().iter_lines()
    events = [json.loads(line) for line in lines]
    assert events[-3] == {"type": "clock", "seconds_left": 0}
    assert events[-2]["type"] == "verdict" and events[-2]["together"]
    assert events[-1]["reason"] == "complete"
    assert all(e.get("text") != "다음 질문" for e in events)
    state = stored(client, scope)
    assert state.status == "decide" and not state.connection and not state.lease
    assert [f.text for f in state.draft.facts] == ["수채화", "짧게"]
    assert not client.get("/api/runs/memory").json()["items"]


@pytest.mark.runtime_db
def test_voice_end_in_silence_needs_no_next_question(service, transport):
    client, scope = service
    base = start(client, "voice")
    transport.emit("session.started")
    transport.emit("session.input_transcript.delta", delta="오늘은 여기까지 할게요.")
    lines = client.post(base + "/voice", json=offer()).raise_for_status().iter_lines()
    events = [json.loads(line) for line in lines]
    assert events[-2]["type"] == "verdict" and not events[-2]["together"]
    assert events[-1]["reason"] == "complete"
    assert stored(client, scope).status == "declined"
    assert any(event["type"] == "session.close" for event in transport.sent)


@pytest.mark.runtime_db
def test_text_review_is_prepared_correctable_and_scoped(service, engine):
    client, scope = service
    assert client.get("/api/config").json()["match"] == match.SUPPORT
    base = start(client, "text")
    body = {"text": ANSWER, "request_id": str(uuid4())}
    for _ in range(2):
        events = [
            json.loads(row)
            for row in client.post(base + "/messages", json=body).raise_for_status().iter_lines()
        ]
        assert events[-2]["text"] == "주로 어디에서 그리세요?"
    before = stored(client, scope)
    assert len(before.messages) == 1 and len(before.draft.facts) == 2
    assert client.get(base + "/review").status_code == 409
    assert client.get("/api/runs/memory").json()["items"] == []
    assert client.post(base + "/decision", json={"together": True}).status_code == 409
    stored(client, scope, expire=True)
    assert client.get(PATH).json()["status"] == "decide"
    assert client.post(base + "/decision", json={"together": True}).json()["status"] == "review"
    other = {"X-API-Key": issue(engine, "other").api_key}
    assert client.get(base + "/review", headers=other).status_code == 404
    assert client.get(base + "/review").json()["segments"] == before.draft.segments
    for invalid in ({"fact": "f1", "text": "인증번호 123456"}, {"fact": "f3", "text": "몰라요"}):
        assert client.put(base + "/review", json={"edits": [invalid]}).status_code == 422
    edits = [{"fact": "f1", "text": "유화"}, {"fact": "f2", "text": ""}]
    for _ in range(2):
        done = client.put(base + "/review", json={"edits": edits}).raise_for_status().json()
        assert done["status"] == "done" and "유화" in str(done["morning"])
    saved = client.get("/api/runs/memory").json()["items"]
    assert len(saved) == 1 and "유화" in saved[0]["text"]
    assert "수채화" not in str(saved) and "짧게" not in str(saved)
    assert "수채화" not in stored(client, scope).model_dump_json()
    client.delete("/api/runs/memory/" + saved[0]["memory_id"]).raise_for_status()
    assert "유화" not in client.get(base + "/morning").text
    assert "유화" not in client.get(PATH).text


@pytest.mark.runtime_db
def test_abort_and_discard(service):
    client, scope = service
    base = start(client, "text")
    client.post(
        base + "/messages", json={"text": ANSWER, "request_id": str(uuid4())}
    ).raise_for_status()
    assert stored(client, scope).draft.facts
    assert client.post(base + "/decision", json={"together": False}).json()["status"] == "declined"
    assert "수채화" not in stored(client, scope).model_dump_json()
    assert not client.get("/api/runs/memory").json()["items"]
    assert start(client, "text") != base


@pytest.mark.runtime_db
@pytest.mark.parametrize("platform", ["ios", "android"])
@pytest.mark.parametrize(
    "agent, selection, expected",
    [
        ("tangerine", {}, "noeul"),
        ("moonhalo", {"voice": "sandeul"}, "sandeul"),
        ("dawnmist", {"voice": "haetsal"}, "noeul"),
        ("berrymilk", {"voice": "haetsal"}, "noeul"),
        ("sprout", {"voice": "hanul"}, "sandeul"),
    ],
)
def test_webrtc_wire_to_prepared_review(
    service, transport, monkeypatch, platform, agent, selection, expected
):
    client, scope = service
    client.headers["X-Hearts-Platform"] = platform
    assert client.get("/api/config").json()["match"] == match.SUPPORT
    base = start(client, "voice", agent)
    assert (
        client.post(base + "/voice", json=offer() | {"sdp": "v=0\r\nm=video 0"}).status_code == 422
    )
    for value in ("custom-id", {"id": "unlisted"}, None):
        assert client.post(base + "/voice", json=offer() | {"voice": value}).status_code == 422
    assert not transport.requests
    assert stored(client, scope).connections == 0
    transport.emit("session.started")
    transport.emit("session.output_transcript.delta", delta="취미는요?")
    transport.emit("session.input_transcript.delta", delta=ANSWER)
    transport.emit("session.output_transcript.delta", delta="어디서 그리세요?")
    original = Match.remaining
    monkeypatch.setattr(
        Match, "remaining", lambda self, now: 0 if self.draft.facts else original(self, now)
    )
    result = client.post(base + "/voice", json=offer() | selection).raise_for_status()
    events = [json.loads(line) for line in result.iter_lines()]
    assert events[0] == {"type": "answer", "sdp": "answer"}
    assert any(e["type"] == "user" for e in events)
    assert events[-2]["type"] == "verdict" and events[-2]["together"]
    assert stored(client, scope).draft.facts[0].quote == "수채화"
    assert transport.requests[0]["session"]["store"] is False
    assert transport.requests[0]["session"]["audio"]["output"]["voice"] == expected
    assert transport.requests[0]["session"]["model"] == "gpt-live-1.2"
    (greeting,) = transport.requests[0]["session"]["input"]
    assert greeting["role"] == "developer"
    assert opening(agent, "ko") in greeting["content"][0]["text"]
    assert not any(e["type"] == "session.commentary.append" for e in transport.sent)
    assert any(e["type"] == "session.close" for e in transport.sent)


@pytest.mark.runtime_db
def test_scope_key_and_rate_gate(service, monkeypatch):
    client, scope = service
    with monkeypatch.context() as ctx:
        ctx.delenv("HEARTS_MATCH_OPENAI_API_KEY")
        assert "match" not in client.get("/api/config").json()
        assert client.get(PATH + "/capabilities").status_code == 404
        assert client.get(PATH).status_code == 404
    monkeypatch.setenv("HEARTS_MATCH_USER_ID", str(uuid4()))
    assert client.get(PATH).status_code == 404
    monkeypatch.setenv("HEARTS_MATCH_USER_ID", str(scope.user_id))
    assert client.get(PATH + "/capabilities").status_code == 404
    assert client.get(PATH).json() == {"status": "none"}
    assert client.get(PATH, headers={"X-Hearts-Platform": "android"}).status_code == 200
    for bad in ["web", "", "android, ios"]:
        assert client.get(PATH, headers={"X-Hearts-Platform": bad}).status_code == 404
        assert "match" not in client.get("/api/config", headers={"X-Hearts-Platform": bad}).json()
    for _ in range(15):
        base = start(client, "text")
        client.post(base + "/decision", json={"together": False}).raise_for_status()
    body = dict(request_id=str(uuid4()), agent="moonhalo", mode="text", consent=True)
    assert client.post(PATH, json=body).status_code == 429


@pytest.mark.runtime_db
def test_last_answer_on_interruption_and_text_resume(service, transport):
    client, scope = service
    base = start(client, "voice")
    transport.emit("session.started")
    transport.emit("session.input_transcript.delta", delta=ANSWER)
    transport.emit("session.closed", reason="remote_hangup")
    lines = client.post(base + "/voice", json=offer()).raise_for_status().iter_lines()
    assert json.loads(list(lines)[-1])["reason"] == "error"
    state = stored(client, scope)
    assert state.connection is None and not state.lease
    assert state.draft.facts[0].text == "수채화"
    assert start(client, "text") == base
    assert stored(client, scope).deadline == state.deadline
    assert client.post(base + "/voice", json=offer()).status_code == 409


@pytest.mark.runtime_db
def test_only_highlight_is_committed(service, monkeypatch):
    client, scope = service
    base = start(client, "text")

    async def structured(**kwargs):
        return composition(candidate(quote=ANSWER, text="수채화"))

    monkeypatch.setattr(gateway, "structured", structured)
    client.post(
        base + "/messages", json={"request_id": str(uuid4()), "text": ANSWER}
    ).raise_for_status()
    stored(client, scope, expire=True)
    assert client.get(PATH).json()["status"] == "decide"
    client.post(base + "/decision", json={"together": True}).raise_for_status()
    client.put(base + "/review", json={"edits": []}).raise_for_status()
    saved = client.get("/api/runs/memory").json()["items"]
    assert len(saved) == 1 and "수채화" in saved[0]["text"] and "짧게" not in str(saved)


def test_only_explicit_corrections_remove_previous_facts():
    previous = grounded(Draft(), "", ANSWER, composition(candidate()))
    partial = grounded(previous, "", "짧게", composition(candidate("짧게", "communication")))
    assert {f.text for f in partial.facts} == {"짧게", "수채화"}
    change = composition(candidate("유화"))
    change.removed = [1]
    corrected = grounded(previous, "", "수채화 아니고 유화예요", change)
    assert [f.text for f in corrected.facts] == ["유화"]
    assert "수채화" not in str(corrected)


@pytest.mark.runtime_db
def test_same_owner_continues_on_other_mobile_platform(service, engine):
    client, scope = service
    client.headers["X-Hearts-Platform"] = "android"
    base = start(client, "text")
    client.post(
        base + "/messages", json={"text": ANSWER, "request_id": str(uuid4())}
    ).raise_for_status()
    before = stored(client, scope)
    other = {"X-API-Key": issue(engine, "different").api_key, "X-Hearts-Platform": "ios"}
    assert client.get(PATH, headers=other).json() == {"status": "none"}
    client.headers["X-Hearts-Platform"] = "ios"
    assert start(client, "text") == base
    assert stored(client, scope).deadline == before.deadline
    stored(client, scope, expire=True)
    assert client.get(PATH).json()["status"] == "decide"
    client.post(base + "/decision", json={"together": True}).raise_for_status()
    client.headers["X-Hearts-Platform"] = "android"
    assert client.get(base + "/review").json()["segments"] == before.draft.segments
    client.put(base + "/review", json={"edits": []}).raise_for_status()
    client.headers["X-Hearts-Platform"] = "ios"
    assert client.get(PATH).json()["status"] == "done"
    assert len(client.get("/api/runs/memory").json()["items"]) == 2


def test_portrait_names_and_korean_endings():
    assert "새싹이에요" in opening("sprout", "ko")
    assert "딸기우유예요" in opening("berrymilk", "ko")
    assert "Sprout" in opening("sprout", "en")
    assert "Berry Milk" in opening("berrymilk", "en")


LIVE = "/api/runs/live-voice"


@pytest.mark.runtime_db
@pytest.mark.parametrize("platform", ["ios", "android"])
@pytest.mark.parametrize("name, expected", [("haetsal", "noeul"), ("hanul", "sandeul")])
def test_portrait_live_is_independent_of_first_chat(service, transport, platform, name, expected):
    client, scope = service
    client.headers.update(
        {"X-Hearts-Platform": platform, "X-Iris-AI-Consent": str(ai_consent.VERSION)}
    )
    payload = offer() | {"voice": name}
    assert client.post(LIVE, json=payload).status_code == 428
    client.put(
        "/api/runs/ai-consent", json={"agreed": True, "revision": 0, "version": ai_consent.VERSION}
    ).raise_for_status()
    transport.emit("session.started")
    transport.emit("session.input_transcript.delta", delta="테스트")
    transport.emit("session.output_transcript.delta", delta="안녕")
    transport.emit("session.closed", reason="remote_hangup", usage={"seconds": 20})
    result = client.post(LIVE, json=payload).raise_for_status()
    assert result.headers["cache-control"] == "no-store"
    assert result.headers["x-accel-buffering"] == "no"
    assert [json.loads(row)["type"] for row in result.iter_lines()] == [
        "answer",
        "ready",
        "user",
        "assistant",
        "end",
    ]
    assert client.post(LIVE, json=payload).status_code == 409
    assert stored(client, scope) is None
    (sent,) = transport.requests
    assert sent["session"]["audio"]["output"]["voice"] == expected
    assert sent["session"]["model"] == "gpt-live-1.2"
    assert sent["session"]["store"] is False
    assert sent["session"]["client"]["data_channel"]["allowed_client_events"] == []


@pytest.mark.runtime_db
def test_portrait_live_rejects_unintended_media_and_unavailable_accounts(
    service, transport, monkeypatch
):
    client, scope = service
    payload = offer() | {"voice": "haetsal"}
    assert client.post(LIVE, json=payload).status_code == 428
    client.headers["X-Iris-AI-Consent"] = str(ai_consent.VERSION)
    client.put(
        "/api/runs/ai-consent", json={"agreed": True, "revision": 0, "version": ai_consent.VERSION}
    ).raise_for_status()
    for changes, status in (
        ({"voice": "private"}, 422),
        ({"consent": False}, 403),
        ({"sdp": payload["sdp"] + "m=application 9 private"}, 422),
        ({"sdp": payload["sdp"] + "m=video 9 private"}, 422),
        ({"sdp": "private" * 12000}, 413),
    ):
        result = client.post(LIVE, json=payload | changes)
        assert result.status_code == status
        assert "private" not in result.text
    assert client.post(LIVE, json=offer()).status_code == 422
    assert client.post(LIVE, headers={"X-Hearts-Platform": "web"}, json=payload).status_code == 404
    monkeypatch.setenv("HEARTS_MATCH_USER_ID", str(uuid4()))
    assert client.post(LIVE, json=payload).status_code == 404
    monkeypatch.setenv("HEARTS_MATCH_USER_ID", str(scope.user_id))
    monkeypatch.delenv("HEARTS_MATCH_OPENAI_API_KEY")
    assert client.post(LIVE, json=payload).status_code == 404
    assert not transport.requests
