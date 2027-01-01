"""Synthetic transcript. Real SDK serialization, authenticated routes and PostgreSQL transactions."""

import json
import os
from time import time
from uuid import uuid4

import pytest

from app.core import gateway
from app.core.developer_keys import issue
from app.memory.extraction import Judgement
from app.memory.match import Candidate, Composition, Draft, blocked, grounded, script
from app.memory.match_store import Match, MatchStore
from app.memory.store import MemoryStore
from app.playground import scope_for
from app.runtime import match
from app.runtime.match_voice import Interview, initial_input

from .api_helpers import shared_client
from .test_live_voice import offer
from .test_live_voice import transport as transport

PATH = "/api/runs/match"
ANSWER = "수채화가 좋아요. 설명은 짧게 해주세요."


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
    assert "10분" in script("moonhalo", "ko", 600)


def test_greeting_uses_selected_language_and_resume_keeps_evidence_unprivileged():
    state = Match(request_id=uuid4(), agent="moonhalo", language="en", mode="voice", deadline=600)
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


def test_names_alone_and_fragment_boundaries():
    state = Match(request_id=uuid4(), agent="dawnmist", language="ko", mode="voice", deadline=600)
    interview = Interview(None, state, None)
    interview.caption("assistant", "어떤 ")
    interview.caption("assistant", "취미요?")
    interview.caption("user", "수채")
    interview.caption("user", "화요")
    interview.caption("assistant", "다음 질문")
    assert interview.turns.get_nowait() == ("어떤 취미요?", "수채화요")
    assert state.remaining(599.1) == 1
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
        assert client.get(PATH + "/capabilities").json()["seconds"] == 600
        client.headers.update({"X-API-Key": key, "X-Hearts-Platform": "ios"})
        scope = scope_for("api", owner)
        yield client, scope


def start(client, mode):
    body = dict(request_id=str(uuid4()), agent="tangerine", mode=mode, consent=True)
    assert client.post(PATH, json=body | {"consent": False}).status_code == 403
    result = client.post(PATH, json=body).raise_for_status().json()
    assert result["seconds_left"] >= 599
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
@pytest.mark.parametrize("selection", [{}, {"voice": "sandeul"}])
def test_webrtc_wire_to_prepared_review(service, transport, monkeypatch, platform, selection):
    client, scope = service
    client.headers["X-Hearts-Platform"] = platform
    assert client.get("/api/config").json()["match"] == match.SUPPORT
    base = start(client, "voice")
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
    assert transport.requests[0]["session"]["audio"]["output"]["voice"] == selection.get(
        "voice", "noeul"
    )
    assert transport.requests[0]["session"]["model"] == "gpt-live-1.2"
    (greeting,) = transport.requests[0]["session"]["input"]
    assert greeting["role"] == "developer"
    assert "반가워요, 귤이에요" in greeting["content"][0]["text"]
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
    for _ in range(3):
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
