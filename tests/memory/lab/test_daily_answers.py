"""오늘의 친해지기 답은 질문마다 가장 늦은 것 하나만 기억한다. 실제 모델을 호출하지 않는다."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.contracts import Memory, PreferenceAnswer
from app.main import create_app
from app.memory.extraction import SEOUL
from app.memory.personalization import remember_answer
from app.memory.store import MemoryStore, SensitiveConsent
from tests.memory.lab.test_memory_list import ME, PATH, on_server, shown
from tests.runtime.api_helpers import HOST, local_client, shared_proxy, web
from tools.memory_lab import db

ANSWERS = PATH + "/answers"
DINNER = "5f8d4a77-8dfa-519f-b481-28594a29714d"
HOTEL = "78eed2b3-d599-5c6e-ad1f-42a2af8ee2e3"
# 한국에서는 이미 다음 날인 3월 3일 월요일이다.
FIRST = datetime(2025, 3, 2, 15, 30, tzinfo=UTC)
SECOND = FIRST + timedelta(days=1)
THIRD = FIRST + timedelta(days=2)
USUAL = "'저녁 메뉴를 고른다면?' 질문에 '늘 가던 단골집'를 고름 (2025-03-03 월요일에 답함)"
NEW = "'저녁 메뉴를 고른다면?' 질문에 '새로 생긴 맛집'를 고름 (2025-03-04 화요일에 답함)"
USUAL_AGAIN = "'저녁 메뉴를 고른다면?' 질문에 '늘 가던 단골집'를 고름 (2025-03-05 수요일에 답함)"


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.memory_db)])
def database(request, monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    if request.param == "memory":
        monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
        yield False
        return
    url = os.environ[db.TEST_URL]
    with db.connect(Path(os.environ[db.TEST_STATE]), url):
        # 로컬 화면의 소유자는 늘 같으므로 앞 시험이 남긴 기억을 비운다.
        db.clear(url)
        monkeypatch.setenv("RUNTIME_DATABASE_URL", url)
        yield True


def body(option, at, question=DINNER):
    return {"question_id": question, "option_id": option, "answered_at": at.isoformat()}


def send(client, option, at, question=DINNER, **kwargs):
    response = client.post(ANSWERS, json=body(option, at, question), **kwargs)
    assert response.status_code == 204, response.text


def watch(client):
    event = asyncio.Event()
    client.app_state["storage"].widget_events[ME] = event
    return event


async def versions(storage):
    found = {}
    await MemoryStore(storage.store, ME).load_active(at=datetime.now(UTC), versions=found)
    return found


async def sources(storage):
    return [m.source for m in (await MemoryStore(storage.store, ME).load()).values()]


@pytest.mark.parametrize(
    ("option", "choice"), [("first", "눈 딱 감고 전화한다"), ("second", "옆집도 맛집일 거야")]
)
def test_phone_booking_records_only_the_hypothetical_choice(database, option, choice):
    with local_client() as client:
        send(client, option, FIRST, "cb5a02e3-6513-5387-8855-3ef4e0ed107d")
        (item,) = shown(client).values()
        assert item["text"] == (
            f"'가 보고 싶던 맛집이 전화 예약만 받는대요.' 질문에 '{choice}'를 고름 "
            "(2025-03-03 월요일에 답함)"
        )


def test_an_answer_is_shown_and_a_resend_changes_nothing(database):
    with local_client() as client:
        event = watch(client)
        send(client, "first", FIRST)
        assert event.is_set()
        (item,) = shown(client).values()
        assert item["text"] == USUAL
        assert item["about_user"] and not item["sensitive"] and item["expires_at"] is None
        assert on_server(client, sources) == [
            f"balance_game_preference:{DINNER}@2025-03-02T15:30:00+00:00"
        ]

        before = on_server(client, versions)
        event.clear()
        send(client, "first", FIRST)
        # 같은 순간을 다른 시간대로 적어도 같은 답이다.
        send(client, "first", FIRST.astimezone(SEOUL))
        # 다시 쓰면 이 기억을 근거로 만든 제안이 닫힌다.
        assert on_server(client, versions) == before and not event.is_set()

    if database:
        with local_client() as client:
            send(client, "first", FIRST)
            assert list(shown(client).values()) == [item]


def test_only_the_latest_answer_to_a_question_is_kept(database):
    with local_client() as client:
        send(client, "second", FIRST, HOTEL)
        (hotel,) = shown(client)

        send(client, "first", FIRST)
        send(client, "second", SECOND)
        assert set(shown(client)) == {hotel, NEW}

        # 늦게 도착한 이전 답은 이미 저장했던 것이든 처음 온 것이든 결과를 바꾸지 않는다.
        event = watch(client)
        send(client, "first", FIRST)
        send(client, "first", SECOND - timedelta(hours=1))
        assert set(shown(client)) == {hotel, NEW} and not event.is_set()

        send(client, "first", THIRD)
        assert event.is_set()
        assert set(shown(client)) == {hotel, USUAL_AGAIN}


def test_a_deleted_answer_does_not_return_on_a_resend(database):
    with local_client() as client:
        send(client, "first", FIRST)
        (item,) = shown(client).values()
        assert client.delete(f"{PATH}/{item['memory_id']}").status_code == 204
        send(client, "first", FIRST)
        assert shown(client) == {}

    with local_client() as client:
        if database:
            send(client, "first", FIRST)
            assert shown(client) == {}
        # 지운 뒤에 새로 고른 답은 저장한다.
        send(client, "second", SECOND)
        assert list(shown(client)) == [NEW]


@pytest.mark.parametrize("newer_first", [True, False])
def test_answers_sent_together_leave_the_latest(database, monkeypatch, newer_first):
    load = MemoryStore.load

    async def slow(self):
        found = await load(self)
        # 잠그지 않으면 두 요청이 모두 저장하기 전의 목록을 본다.
        await asyncio.sleep(0.05)
        return found

    async def together(storage):
        answers = [
            PreferenceAnswer.model_validate(raw)
            for raw in (body("second", SECOND), body("first", FIRST))
        ]
        if not newer_first:
            answers.reverse()
        await asyncio.gather(
            *(
                remember_answer(MemoryStore(storage.store, ME), answer, now=datetime.now(UTC))
                for answer in answers
            )
        )

    monkeypatch.setattr(MemoryStore, "load", slow)
    with local_client() as client:
        on_server(client, together)
        assert list(shown(client)) == [NEW]
        # 같은 시각의 다른 답은 먼저 저장한 답을 바꾸지 않는다.
        send(client, "first", SECOND)
        assert list(shown(client)) == [NEW]


def test_an_old_answer_edited_during_the_save_is_still_replaced(database, monkeypatch):
    remember = MemoryStore.remember

    async def edited_meanwhile(self, *args, **kwargs):
        saved = await remember(self, *args, **kwargs)
        for key, memory in (await self.load()).items():
            if memory.text == USUAL:
                edited = memory.model_copy(update={"text": "늘 가던 곳이 편해"})
                assert await self.replace(key, edited, sensitive=False, consent=SensitiveConsent())
        return saved

    with local_client() as client:
        send(client, "first", FIRST)
        with monkeypatch.context() as patch:
            patch.setattr(MemoryStore, "remember", edited_meanwhile)
            send(client, "second", SECOND)
        assert list(shown(client)) == [NEW]


def test_an_unconfirmed_change_is_an_error_and_a_resend_finishes_it(database, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError(NEW)

    async def unconfirmed(self, keys):
        return []

    with local_client() as client:
        send(client, "first", FIRST)
        for name, broken in (
            ("load", fail),
            ("remember", fail),
            ("forget", fail),
            ("forget", unconfirmed),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(MemoryStore, name, broken)
                response = client.post(ANSWERS, json=body("second", SECOND))
            assert response.status_code == 503 and "맛집" not in response.text
            # 실패해도 마지막으로 저장한 답이 사라지지 않는다.
            assert USUAL in shown(client)
        send(client, "second", SECOND)
        assert list(shown(client)) == [NEW]


def test_unknown_answers_are_rejected(database):
    now = datetime.now(UTC)
    with local_client() as client:
        for wrong in (
            body("first", FIRST, str(uuid4())),
            body("third", FIRST),
            body("늘 가던 단골집", FIRST),
            body("first", now + timedelta(hours=25)),
            body("first", FIRST.replace(tzinfo=None)),
            body("first", FIRST) | {"text": "내가 쓴 말"},
        ):
            assert client.post(ANSWERS, json=wrong).status_code == 422
        assert shown(client) == {}
        # 기기의 시계가 조금 빠른 것은 받는다.
        send(client, "first", now + timedelta(hours=23))
        assert len(shown(client)) == 1


def test_nothing_is_saved_while_memory_is_off(database, monkeypatch):
    with local_client() as client:
        with monkeypatch.context() as patch:
            patch.setenv("HEARTS_MEMORY", "0")
            assert client.post(ANSWERS, json=body("first", FIRST)).status_code == 404
        assert shown(client) == {}


def test_a_late_upload_does_not_look_newer_than_what_was_said_later(database):
    async def say_later(storage):
        said = Memory(text="오늘은 새로운 곳에 가고 싶어", source="chat", about_user=True)
        await MemoryStore(storage.store, ME).remember(uuid4(), [said], said_at=SECOND)

    async def newest_last(storage):
        return [m.text for m in (await MemoryStore(storage.store, ME).load()).values()]

    with local_client() as client:
        on_server(client, say_later)
        # 연결이 끊긴 동안 앱에 남아 있던 답이다.
        send(client, "first", FIRST)
        assert on_server(client, newest_last) == [USUAL, "오늘은 새로운 곳에 가고 싶어"]


def test_another_owner_does_not_see_or_replace_the_answer(monkeypatch):
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    proxy = shared_proxy(monkeypatch)
    with TestClient(create_app(), base_url=f"http://{HOST}", headers=proxy) as client:
        send(client, "first", FIRST, headers=web("dev1"))
        assert shown(client, headers=web("dev2")) == {}
        send(client, "second", SECOND, headers=web("dev2"))
        assert list(shown(client, headers=web("dev1"))) == [USUAL]
        assert list(shown(client, headers=web("dev2"))) == [NEW]
        # 로그인하지 않은 요청은 저장하지 않는다.
        assert client.post(ANSWERS, json=body("first", THIRD)).status_code == 403
