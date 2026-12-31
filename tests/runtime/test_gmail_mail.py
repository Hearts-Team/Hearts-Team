"""새 메일 신호. 실제 라우터와 인증을 거치고 Google과 KMS는 대역이다. 메일은 모두 지어낸 값이다."""

import asyncio
import base64
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from app import deploy_check
from app.contracts import DeviceRegistration
from app.contracts.agenda import AgendaEntry
from app.core import gateway
from app.integration import gmail_connection, gmail_mail
from app.integration.connections import (
    ConnectionStore,
    TokenCipher,
    connections,
    mail_notices,
)
from app.integration.connectors import schedule
from app.integration.connectors.gmail import API
from app.integration.mail_notices import CHECK_MAIL
from app.interaction import booking
from app.interaction.booking_outbox import BookingOutbox
from app.playground import scope_for
from app.proactivity import mail_run
from app.proactivity.booking_store import BookingStore
from app.runtime import router
from tests.integration.test_connections import FakeKms, error

from .api_helpers import HOST, issue, login, shared_client
from .test_gmail_connection import IOS, WEB, FakeGoogle

CONNECT = gmail_connection.PATH
PUSH = gmail_mail.PUSH_PATH
TOPIC = "projects/fake/topics/mail"
ACCOUNT = "push@fake.iam.gserviceaccount.com"
EMAIL = "tester@example.com"
MARK = "trial-123"
BODY = "schedule-change-private-body"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeGmail(FakeGoogle):
    """메일함 하나. Google 인증 서버의 대역도 겸한다."""

    def __init__(self):
        super().__init__()
        self.latest = 1000
        self.mails = []
        self.calls = []
        self.gmail_down = self.expired = False
        self.during_history = lambda: None

    def deliver(self, subject):
        self.latest += 7
        self.mails.append((self.latest, subject))

    def __call__(self, request):
        if not str(request.url).startswith(API):
            return super().__call__(request)
        path = str(request.url.copy_with(query=None)).removeprefix(API + "/")
        self.calls.append(path)
        if self.gmail_down:
            return httpx.Response(500, text="made-up-secret")
        if path == "profile":
            return httpx.Response(200, json={"emailAddress": EMAIL, "historyId": str(self.latest)})
        if path == "watch":
            assert json.loads(request.content)["topicName"] == TOPIC
            return httpx.Response(200, json={"historyId": "1", "expiration": "1"})
        if path == "stop":
            return httpx.Response(204)
        if path == "history":
            start = int(request.url.params["startHistoryId"])
            if self.expired:
                return httpx.Response(404, json={})
            found = [
                {"id": str(n), "messagesAdded": [{"message": {"id": f"m{n}"}}]}
                for n, _ in self.mails
                if n > start
            ]
            latest = str(self.latest)
            self.during_history()
            return httpx.Response(200, json={"history": found, "historyId": latest})
        number = int(path.removeprefix("messages/m"))
        if request.url.params["format"] == "full":
            if self.scope != gmail_connection.GMAIL_READONLY:
                return httpx.Response(403, text="made-up-secret")
            body = {"data": base64.urlsafe_b64encode(BODY.encode()).decode()}
            return httpx.Response(200, json={"payload": {"mimeType": "text/plain", "body": body}})
        headers = [
            {"name": "Subject", "value": dict(self.mails)[number]},
            {"name": "From", "value": "friend@example.com"},
        ]
        return httpx.Response(
            200,
            json={
                "id": f"m{number}",
                "internalDate": "1798600000000",
                "payload": {"headers": headers},
            },
        )


@pytest.fixture
def google():
    return FakeGmail()


@pytest.fixture
def kms():
    return FakeKms()


@pytest.fixture
def clock():
    return [0.0]


@pytest.fixture
def mail(proxy, engine, monkeypatch, google, kms, clock):
    monkeypatch.delenv("HEARTS_MAIL_TRIAL_OWNER", raising=False)
    monkeypatch.delenv("HEARTS_MAIL_TRIAL_MARK", raising=False)

    def http():
        return httpx.Client(transport=httpx.MockTransport(google))

    connection = gmail_connection.GmailConnections(
        ConnectionStore(engine, TokenCipher(kms, "fake-key")),
        gmail_connection._client(WEB, "fake-client-secret"),
        gmail_connection._client(IOS),
        http(),
        now=lambda: clock[0],
    )
    service = gmail_mail.GmailMail(
        connection,
        TOPIC,
        ACCOUNT,
        f"https://{HOST}{PUSH}",
        lambda token: KEY.public_key(),
        http(),
        now=lambda: clock[0],
    )
    monkeypatch.setattr(gmail_connection, "from_env", lambda: connection)
    monkeypatch.setattr(gmail_mail, "from_env", lambda *_: service)
    return service


@pytest.fixture
def client(proxy, mail):
    with shared_client(proxy) as client:
        yield client


@pytest.fixture
def me(client):
    return {"X-API-Key": issue(client)["api_key"]}


def bearer(key=KEY, **changes):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": f"https://{HOST}{PUSH}",
        "email": ACCOUNT,
        "email_verified": True,
        "iat": now,
        "exp": now + 3600,
    } | changes
    return {"Authorization": "Bearer " + jwt.encode(claims, key, algorithm="RS256")}


def signal(client, history_id, email=EMAIL, headers=None):
    data = json.dumps({"emailAddress": email, "historyId": history_id}).encode()
    body = {"message": {"data": base64.urlsafe_b64encode(data).decode()}, "subscription": "s"}
    return client.post(PUSH, json=body, headers=headers or bearer()).status_code


def connect(client, me, code="code-1"):
    assert client.put(CONNECT, json={"code": code}, headers=me).status_code == 200


def web(client, me):
    """같은 키로 웹에 로그인해서 본 화면."""
    login(client, {"api_key": me["X-API-Key"]})
    reply = client.get("/runs/gmail")
    assert reply.status_code == 200, reply.text
    return reply.json()


def subjects(client, me):
    return [m["subject"] for m in web(client, me)["mails"]]


def row(engine):
    with engine.connect() as conn:
        return conn.execute(sa.select(connections)).one()


def test_new_mail_reaches_the_web_page(client, me, google, engine):
    google.deliver("연결하기 전 메일")
    assert web(client, me)["status"] == "not_connected"
    connect(client, me)
    assert "watch" in google.calls
    assert web(client, me) == {"status": "watching", "mails": []}

    google.deliver("첫 번째")
    google.deliver("두 번째")
    assert signal(client, google.latest) == 204
    shown = web(client, me)["mails"]
    assert [m["subject"] for m in shown] == ["두 번째", "첫 번째"]
    assert shown[0]["sender"] == "friend@example.com" and shown[0]["received_at"]
    assert row(engine).cursor == str(google.latest)


class Script(FakeMessagesListChatModel):
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


def choose(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


@pytest.fixture
def trial(proxy, mail, google, monkeypatch):
    monkeypatch.setenv("HEARTS_MAIL_TRIAL_OWNER", "dev1")
    monkeypatch.setenv("HEARTS_MAIL_TRIAL_MARK", MARK)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    script = Script(responses=[])
    monkeypatch.setattr(gateway, "build", lambda role, routes: script)
    google.scope = gmail_connection.GMAIL_READONLY
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client)["api_key"]}
        yield client, me, script


def judged(client, me):
    login(client, {"api_key": me["X-API-Key"]})
    deadline = time.monotonic() + 5
    while True:
        latest = client.get("/runs/gmail").raise_for_status().json()["mails"][0]
        judgment = latest["judgment"]
        if judgment and judgment["status"] != "running":
            return judgment
        assert time.monotonic() < deadline, latest
        time.sleep(0.01)


def test_trial_judges_once_and_only_keeps_steps_with_mail(
    trial, google, engine, caplog, monkeypatch
):
    caplog.set_level(logging.INFO)
    client, me, model = trial
    storage = client.app_state["storage"]

    class TrialAgenda:
        def __init__(self, store, owner):
            assert store is storage.store and owner == scope_for("api", "dev1")

        async def entries(self, period):
            assert period.start.date().isoformat() == "2030-04-08"
            return [
                AgendaEntry(event_id=uuid4(), revision=uuid4(), title="면접", deadline=period.start)
            ]

    monkeypatch.setattr(schedule, "Agenda", TrialAgenda)
    model.responses = [
        choose("read_new_mail"),
        choose("get_schedule", day="2030-04-08"),
        AIMessage(content="면접 시각이 바뀌었어요."),
    ]
    connect(client, me)
    google.deliver(f"일정 변경 {MARK}")
    assert signal(client, google.latest) == signal(client, google.latest) == 204

    judgment = judged(client, me)
    assert judgment["status"] == "notify"
    assert judgment["message"] == "면접 시각이 바뀌었어요."
    steps = judgment["steps"]
    assert [s["stage"] for s in steps] == [
        "model_input",
        "model_choice",
        "tool",
        "tool",
        "model_input",
        "model_choice",
        "tool",
        "tool",
        "model_input",
        "model_choice",
        "result",
    ]
    assert len(model.seen) == 3
    assert BODY not in str(steps[0]) and MARK in str(steps[0])
    assert steps[1]["calls"] == [{"tool": "read_new_mail", "args": {}}]
    assert steps[5]["calls"] == [{"tool": "get_schedule", "args": {"day": "2030-04-08"}}]
    assert BODY in steps[4]["added"][-1]["text"] == model.seen[1][-1].text
    assert "면접" in steps[8]["added"][-1]["text"] and BODY not in str(steps[8])
    assert steps[9]["text"] == steps[-1]["message"] == judgment["message"]
    for step in (steps[3], steps[7]):
        assert step["outcome"] == "succeeded" and step["ms"] >= 0

    # 공용 체크포인트에는 임시로도 저장하지 않는다.
    assert not list(storage.saver.list(None))
    with engine.connect() as conn:
        assert BODY not in "\n".join(conn.connection.driver_connection.iterdump())
    assert BODY not in caplog.text and MARK not in caplog.text
    assert client.delete(CONNECT, headers=me).status_code == 200
    assert web(client, me)["mails"] == []
    connect(client, me, "code-2")
    assert web(client, me)["mails"] == []


@pytest.fixture
def phone(engine, monkeypatch):
    """발송함과 DB는 실제 코드이고 Google로 나가는 전송만 대역이다. 서버처럼 연결과 같은 DB를 쓴다."""
    db = engine
    sent = []

    async def send(token, push):
        sent.append((token, push))

    sender = SimpleNamespace(send=send)
    outbox = BookingOutbox(BookingStore(db), db, {"android": sender, "ios": sender})

    @asynccontextmanager
    async def delivering(checks):
        worker = asyncio.create_task(outbox.run())
        try:
            yield
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    @asynccontextmanager
    async def running(storage, phone):
        yield SimpleNamespace(
            providers=None,
            store=outbox.store,
            outbox=outbox,
            operations=None,
            inquiry_ready=False,
            delivering=delivering,
        )

    monkeypatch.setattr(booking, "running", running)
    for platform, token in (("android", "test-device:" + "x" * 40), ("ios", "ab" * 32)):
        outbox.store.register_device(
            scope_for("api", "dev1"),
            uuid4(),
            DeviceRegistration(platform=platform, push_token=token),
        )
    return SimpleNamespace(sent=sent, outbox=outbox)


def pushed(phone, count):
    deadline = time.monotonic() + 5
    while len(phone.sent) < count:
        assert time.monotonic() < deadline, phone.sent
        time.sleep(0.01)
    return phone.sent


def test_worthwhile_mail_reaches_only_its_owners_android_phone_once(phone, trial, google, engine):
    client, me, model = trial
    model.responses = [
        AIMessage(content="알리지 않음: 광고"),
        AIMessage(content="회의가 발표와 겹쳐요."),
        choose("ask_user", question="어느 쪽을 옮길까요?", options=["회의", "발표"]),
    ]
    connect(client, me)
    google.deliver(f"광고 {MARK}")
    assert signal(client, google.latest) == 204
    assert judged(client, me)["status"] == "quiet"

    google.deliver(f"회의 {MARK}")
    assert signal(client, google.latest) == signal(client, google.latest) == 204
    judgment = judged(client, me)
    ((token, push),) = pushed(phone, 1)
    assert token.startswith("test-device:") and push.kind == "mail"
    assert str(push.reference_id) == judgment["notice_id"]
    # Google에는 번호만 가고 문구는 본인 키로만 읽는다.
    assert "발표" not in push.model_dump_json()
    path = f"/api/runs/mail-notices/{push.reference_id}"
    assert client.get(path, headers=me).json() == {
        "message": "회의가 발표와 겹쳐요.",
        "replaces": [],
    }
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    assert client.get(path, headers=other).status_code == 404

    google.deliver(f"질문 {MARK}")
    assert signal(client, google.latest) == 204
    sent = pushed(phone, 2)
    assert len({p.reference_id for _, p in sent}) == len(sent) == 2
    # iPhone도 등록했지만 보낼 기기가 아니므로 기다리지 않는다.
    deadline = time.monotonic() + 5
    while phone.outbox.store.unsent_pushes():
        assert time.monotonic() < deadline
        time.sleep(0.01)

    assert client.delete(CONNECT, headers=me).status_code == 200
    assert client.get(path, headers=me).status_code == 404


def test_correction_replaces_the_earlier_notice(phone, trial, google):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 B홀로 바뀌었어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 C홀로 정정됐어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 다시 A홀이에요."),
    ]
    connect(client, me)
    notices = []
    for count, subject in enumerate(("변경", "정정", "재정정"), 1):
        google.deliver(f"{subject} {MARK}")
        assert signal(client, google.latest) == 204
        pushed(phone, count)
        notices.append(judged(client, me)["notice_id"])

    assert len(set(notices)) == 3
    assert "이미 보낸 알림" not in str(model.seen[0])
    assert "장소가 B홀로 바뀌었어요." in str(model.seen[1])
    # 세 번째 메일에는 남아 있는 알림만 보여 준다.
    assert "장소가 C홀로 정정됐어요." in str(model.seen[3])
    assert "B홀" not in str(model.seen[3])

    def read(notice):
        return client.get(f"/api/runs/mail-notices/{notice}", headers=me)

    assert [read(notice).status_code for notice in notices] == [404, 404, 200]
    assert read(notices[2]).json() == {
        "message": "장소가 다시 A홀이에요.",
        "replaces": notices[:2],
    }


def ask(client, me, message):
    started = client.post("/api/runs", json={"message": message, "mode": "openai"}, headers=me)
    assert started.status_code == 202, started.text
    path = f"/api/runs/{started.json()['run_id']}"
    client.get(path + "/events", headers=me).raise_for_status()
    return client.get(path, headers=me).raise_for_status().json()


def test_chat_answers_from_the_notice_that_still_stands(phone, trial, google):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 B홀로 바뀌었어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 C홀로 정정됐어요."),
        choose("get_mail_notices"),
        AIMessage(content="C홀로 가시면 돼요."),
        choose("get_mail_notices"),
        AIMessage(content="확인할 수 있는 알림이 없어요."),
    ]
    connect(client, me)
    for count, subject in enumerate(("변경", "정정"), 1):
        google.deliver(f"{subject} {MARK}")
        assert signal(client, google.latest) == 204
        pushed(phone, count)

    model.seen.clear()
    assert ask(client, me, "그래서 어디로 가?")["message"] == "C홀로 가시면 돼요."
    # 도구를 부르기 전에는 메일 알림을 모델에 보내지 않는다.
    assert "C홀" not in str(model.seen[0])
    shown = model.seen[1][-1].text
    assert "장소가 C홀로 정정됐어요." in shown and f"정정 {MARK}" in shown
    assert "B홀" not in shown and BODY not in str(model.seen)

    assert client.delete(CONNECT, headers=me).status_code == 200
    assert ask(client, me, "그래서 어디로 가?")["status"] == "completed"
    assert "확인할 수 있는 메일 알림이 없습니다" in model.seen[-1][-1].text


def test_chat_still_finds_the_notice_after_a_restart(phone, trial, google, mail):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 C홀로 바뀌었어요."),
        choose("get_mail_notices"),
        AIMessage(content="C홀로 가시면 돼요."),
    ]
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    pushed(phone, 1)
    mail._recent.clear()
    assert ask(client, me, "그래서 어디로 가?")["message"] == "C홀로 가시면 돼요."
    assert "장소가 C홀로 바뀌었어요." in model.seen[-1][-1].text


def test_chat_does_not_mistake_an_outage_for_no_notice(phone, trial, google, kms, caplog):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 C홀로 바뀌었어요."),
        choose("get_mail_notices"),
        AIMessage(content="지금은 확인하지 못했어요."),
    ]
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    pushed(phone, 1)
    kms.failure = error("ThrottlingException")
    ask(client, me, "그래서 어디로 가?")
    shown = model.seen[-1][-1].text
    assert "확인하지 못했습니다" in shown and "C홀" not in shown
    assert "mail_notice_lookup_failed reason=TokenUnavailable" in caplog.text
    assert "C홀" not in caplog.text


def test_only_the_trial_owner_gets_mail_notices_after_a_restart(trial):
    app = trial[0].app
    assert router._mail_notices(app, scope_for("api", "dev1"))() == ([], 0)
    assert router._mail_notices(app, scope_for("api", "dev2")) is None
    assert router._mail_notices(app, scope_for("web", "dev1")) is None


def test_chat_of_other_owners_has_no_mail_notices(trial):
    client, _, model = trial
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    model.responses = [choose("get_mail_notices"), AIMessage(content="알 수 없어요.")]
    ask(client, other, "그래서 어디로 가?")
    assert "get_mail_notices" not in str(model.seen[0])
    assert "notice" not in model.seen[-1][-1].text.replace("get_mail_notices", "")


def test_replaced_notice_that_was_not_sent_yet_is_dropped(phone, trial, google):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 B홀로 바뀌었어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 C홀로 정정됐어요."),
    ]
    phone.outbox.senders = {}
    connect(client, me)
    # 두 통이 신호 하나로 함께 와도 온 순서대로 판단한다.
    google.deliver(f"변경 {MARK}")
    google.deliver(f"정정 {MARK}")
    assert signal(client, google.latest) == 204
    latest = judged(client, me)["notice_id"]
    deadline = time.monotonic() + 5
    while len(waiting := phone.outbox.store.unsent_pushes()) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    sendable = {
        str(item.push.reference_id): asyncio.run(phone.outbox._deliverable(item))
        for item in waiting
    }
    assert sendable.pop(latest) is True
    assert list(sendable.values()) == [False]


@pytest.mark.parametrize(
    ("answers", "left"),
    [
        # 고르고도 알리지 않기로 하면 옛 알림을 지우지 않는다.
        ([choose("replace_notice", number=1), AIMessage(content="알리지 않음: 같은 내용")], 1),
        ([choose("replace_notice", number=2), AIMessage(content="새 소식이에요.")], 2),
        ([AIMessage(content="다른 일이에요.")], 2),
    ],
)
def test_earlier_notice_stays_unless_it_is_replaced(phone, trial, google, answers, left):
    client, me, model = trial
    model.responses = [AIMessage(content="장소가 B홀로 바뀌었어요."), *answers]
    connect(client, me)
    for subject in ("변경", "다음"):
        google.deliver(f"{subject} {MARK}")
        assert signal(client, google.latest) == 204
        judged(client, me)
    mails = web(client, me)["mails"]
    assert mails[0]["judgment"]["replaces"] == []
    assert len([m for m in mails if m["judgment"]["notice_id"]]) == left


def test_correction_after_a_restart_still_finds_the_earlier_notice(phone, trial, google, mail):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 B홀로 바뀌었어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 C홀로 정정됐어요."),
    ]
    connect(client, me)
    google.deliver(f"변경 {MARK}")
    assert signal(client, google.latest) == 204
    ((_, first),) = pushed(phone, 1)
    mail._recent.clear()  # 서버를 다시 켜면 메모리는 비어 있다.
    google.deliver(f"정정 {MARK}")
    assert signal(client, google.latest) == 204
    _, (_, second) = pushed(phone, 2)

    def read(push):
        return client.get(f"/api/runs/mail-notices/{push.reference_id}", headers=me)

    assert read(first).status_code == 404
    assert read(second).json() == {
        "message": "장소가 C홀로 정정됐어요.",
        "replaces": [str(first.reference_id)],
    }


def test_wrong_notice_is_withdrawn_when_the_correction_cannot_be_encrypted(
    phone, trial, google, kms, monkeypatch
):
    client, me, model = trial
    model.responses = [
        AIMessage(content="장소가 B홀로 바뀌었어요."),
        choose("replace_notice", number=1),
        AIMessage(content="장소가 C홀로 정정됐어요."),
    ]
    monkeypatch.setattr(mail_run, "RETRY_AFTER", (0.01,) * 5)
    connect(client, me)
    google.deliver(f"변경 {MARK}")
    assert signal(client, google.latest) == 204
    ((_, first),) = pushed(phone, 1)

    def refuse(**kwargs):
        raise error("ThrottlingException", "Encrypt")

    monkeypatch.setattr(kms, "encrypt", refuse)
    google.deliver(f"정정 {MARK}")
    assert signal(client, google.latest) == 204
    _, (_, second) = pushed(phone, 2)
    assert client.get(f"/api/runs/mail-notices/{first.reference_id}", headers=me).status_code == 404
    assert client.get(f"/api/runs/mail-notices/{second.reference_id}", headers=me).json() == {
        "message": CHECK_MAIL,
        "replaces": [str(first.reference_id)],
    }


def test_notice_is_not_sent_after_the_mail_is_forgotten(phone, trial, google):
    client, me, model = trial
    model.responses = [AIMessage(content="회의가 발표와 겹쳐요.")]
    phone.outbox.senders = {}
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    judged(client, me)
    deadline = time.monotonic() + 5
    while not phone.outbox.store.unsent_pushes():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    (item,) = phone.outbox.store.unsent_pushes()
    assert asyncio.run(phone.outbox._deliverable(item))
    assert client.delete(CONNECT, headers=me).status_code == 200
    assert not asyncio.run(phone.outbox._deliverable(item))


def test_notice_survives_a_restart_and_a_full_inbox(phone, trial, google, mail, engine):
    client, me, model = trial
    model.responses = [AIMessage(content="장소가 B홀로 바뀌었어요.")]
    connect(client, me)
    google.deliver(f"비밀 제목 {MARK}")
    assert signal(client, google.latest) == 204
    ((_, push),) = pushed(phone, 1)
    for n in range(gmail_mail.RECENT + 1):
        google.deliver(f"평소 메일 {n}")
    assert signal(client, google.latest) == 204
    mail._recent.clear()  # 서버를 다시 켜면 메모리는 비어 있다.
    path = f"/api/runs/mail-notices/{push.reference_id}"
    assert client.get(path, headers=me).json() == {
        "message": "장소가 B홀로 바뀌었어요.",
        "replaces": [],
    }
    (found,) = mail.notices.from_sender(scope_for("api", "dev1"), "Friend <FRIEND@example.com>")
    assert found.subject == f"비밀 제목 {MARK}"
    with engine.connect() as conn:
        stored = repr(tuple(conn.execute(sa.select(mail_notices)).one()))
    for secret in ("B홀", "비밀 제목", "friend@example.com", BODY):
        assert secret not in stored


@pytest.mark.parametrize("recovers", [True, False])
def test_failed_save_is_retried_and_sent_once(
    phone, trial, google, kms, engine, monkeypatch, caplog, recovers
):
    caplog.set_level(logging.INFO)
    client, me, model = trial
    model.responses = [AIMessage(content="장소가 C홀로 정정됐어요.")]
    connect(client, me)
    monkeypatch.setattr(mail_run, "RETRY_AFTER", (0.01, 0.01, 0.01))
    attempts = []

    def encrypt(**kwargs):
        attempts.append(1)
        if not recovers or len(attempts) < 3:
            raise error("ThrottlingException", "Encrypt")
        return FakeKms.encrypt(kms, **kwargs)

    monkeypatch.setattr(kms, "encrypt", encrypt)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    deadline = time.monotonic() + 5
    last = "status=queued" if recovers else "status=failed"
    while not any(last in r.getMessage() for r in caplog.records if r.name == mail_run.__name__):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    with engine.connect() as conn:
        saved = conn.execute(sa.select(mail_notices)).all()
    if recovers:
        ((_, push),) = pushed(phone, 1)
        assert [row.notice_id for row in saved] == [push.reference_id] and len(attempts) == 3
    else:
        assert saved == [] and phone.sent == [] and len(attempts) == 4
        assert judged(client, me)["notice_id"] is None
    assert "C홀" not in caplog.text


def test_kms_outage_is_not_reported_as_a_missing_notice(phone, trial, google, kms):
    client, me, model = trial
    model.responses = [AIMessage(content="회의가 발표와 겹쳐요.")]
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    ((_, push),) = pushed(phone, 1)
    path = f"/api/runs/mail-notices/{push.reference_id}"
    kms.failure = error("ThrottlingException")
    assert client.get(path, headers=me).status_code == 503
    kms.failure = None
    assert client.get(path, headers=me).status_code == 200


def test_trial_ignores_unmarked_mail_and_other_owners(trial, google):
    client, me, model = trial
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    connect(client, me)
    connect(client, other, "code-2")
    google.deliver("평소 메일")
    assert signal(client, google.latest) == 204
    assert web(client, me)["mails"][0]["judgment"] is None
    assert client.delete(CONNECT, headers=me).status_code == 200
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    received = web(client, other)["mails"][0]
    assert received["subject"] == MARK and received["judgment"] is None
    assert not model.seen


def test_refused_body_is_a_failed_tool_not_a_failed_judgment(trial, google, caplog):
    client, me, model = trial
    google.scope = "https://www.googleapis.com/auth/gmail.metadata"
    model.responses = [choose("read_new_mail"), AIMessage(content="알리지 않음: 확인할 수 없음")]
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    judgment = judged(client, me)
    assert judgment["status"] == "quiet"
    assert judgment["steps"][3]["outcome"] == "failed"
    assert "본문을 읽지 못했습니다" in model.seen[1][-1].text
    assert "made-up-secret" not in str(judgment) + caplog.text


def test_question_and_options_are_kept_with_the_mail(trial, google):
    client, me, model = trial
    model.responses = [choose("ask_user", question="어느 날인가요?", options=["월요일", "화요일"])]
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    judgment = judged(client, me)
    assert judgment["status"] == "question" and judgment["message"] == "어느 날인가요?"
    question = judgment["steps"][-1]["question"]
    assert [o["label"] for o in question["options"]] == ["월요일", "화요일"]


def test_model_error_keeps_only_the_error_type(trial, google, monkeypatch, caplog):
    client, me, _ = trial

    def fail(*args, **kwargs):
        raise RuntimeError(BODY)

    monkeypatch.setattr(Script, "_generate", fail)
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    judgment = judged(client, me)
    assert judgment["status"] == "failed"
    assert {"stage": "model_error", "kind": "RuntimeError"} in judgment["steps"]
    assert BODY not in str(judgment) + caplog.text


@pytest.mark.parametrize("change", ["disconnect", "reconnect", "delete"])
def test_forgetting_mail_cancels_a_pending_judgment(
    trial, google, mail, engine, monkeypatch, change
):
    client, me, _ = trial
    started, cancelled = threading.Event(), threading.Event()

    async def pause(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(Script, "_agenerate", pause)
    connect(client, me)
    google.deliver(MARK)
    assert signal(client, google.latest) == 204
    assert started.wait(3)
    assert web(client, me)["mails"][0]["judgment"]["status"] == "running"
    if change == "delete":
        with engine.begin() as conn:
            conn.execute(connections.delete())
        mail.renew()
    elif change == "reconnect":
        connect(client, me, "code-2")
    else:
        assert client.delete(CONNECT, headers=me).status_code == 200
    assert cancelled.wait(3)
    assert web(client, me)["mails"] == []


def test_only_mail_of_the_same_person_waits_for_its_turn():
    async def check():
        runs = mail_run.MailRuns(None, SimpleNamespace(), scope_for("api", "a"), MARK)
        started, release = [], asyncio.Event()

        async def handle(event, item, judgment):
            started.append(item)
            await release.wait()

        runs._handle = handle
        tasks = [
            asyncio.create_task(runs._run(SimpleNamespace(scope=scope), name, None))
            for scope, name in ((scope_for("api", n[0]), n) for n in ("a1", "a2", "b1"))
        ]
        for _ in range(20):
            await asyncio.sleep(0)
        assert started == ["a1", "b1"]
        release.set()
        await asyncio.gather(*tasks)
        assert started == ["a1", "b1", "a2"]

    asyncio.run(check())


def test_hook_failure_does_not_lose_the_mail_or_request_redelivery(
    client, me, mail, google, caplog
):
    def broken(event, item):
        raise RuntimeError(item.subject)

    mail.on_mail = broken
    connect(client, me)
    google.deliver("비밀 제목")
    assert signal(client, google.latest) == 204
    assert subjects(client, me) == ["비밀 제목"]
    assert "비밀 제목" not in caplog.text


@pytest.mark.parametrize(("owner", "mark"), [("dev1", ""), ("", MARK), ("dev1", "12345")])
def test_invalid_trial_blocks_startup_and_rollout(proxy, engine, monkeypatch, owner, mark):
    monkeypatch.setenv("HEARTS_MAIL_TRIAL_OWNER", owner)
    monkeypatch.setenv("HEARTS_MAIL_TRIAL_MARK", mark)
    with pytest.raises(RuntimeError, match="HEARTS_MAIL_TRIAL_MARK"):
        shared_client(proxy)
    with pytest.raises(SystemExit, match="DEPLOY_CHECK_FAILED mail_trial"):
        deploy_check.main()


def test_repeated_or_late_signal_reads_nothing_again(client, me, google):
    connect(client, me)
    google.deliver("한 번")
    signal(client, google.latest)
    google.calls.clear()
    assert signal(client, google.latest) == signal(client, google.latest - 1) == 204
    assert google.calls == []
    assert subjects(client, me) == ["한 번"]


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": ""},
        {"Authorization": "Bearer not-a-token"},
        bearer(OTHER_KEY),
        bearer(aud="https://other.example/gmail/push"),
        bearer(email="someone@fake.iam.gserviceaccount.com"),
        bearer(email_verified=False),
        bearer(iss="https://evil.example"),
        bearer(exp=1),
    ],
)
def test_forged_signal_is_refused_before_reading(client, me, google, headers):
    connect(client, me)
    google.deliver("비밀")
    google.calls.clear()
    assert signal(client, google.latest, headers=headers) == 401
    assert google.calls == []


def test_useless_signals_are_dropped_and_large_ones_refused(client, me, google):
    connect(client, me)
    google.calls.clear()
    assert signal(client, 9999, email="stranger@example.com") == 204
    for body in (b"", b"[]", b'{"message": {"data": "!"}}'):
        assert client.post(PUSH, content=body, headers=bearer()).status_code == 204
    assert client.post(PUSH, content=b"x" * 20_000, headers=bearer()).status_code == 413
    assert google.calls == []


@pytest.mark.parametrize("broken", ["gmail", "google", "kms"])
def test_outage_asks_google_to_send_again(client, me, google, kms, clock, broken, caplog):
    connect(client, me)
    google.deliver("장애 중 메일")
    clock[0] = 3600  # 접근 토큰이 만료돼 KMS와 Google을 다시 부른다.
    google.gmail_down = broken == "gmail"
    google.down = broken == "google"
    kms.failure = error("ThrottlingException") if broken == "kms" else None
    assert signal(client, google.latest) == 503
    google.gmail_down = google.down = False
    kms.failure = None
    assert signal(client, google.latest) == 204
    assert subjects(client, me) == ["장애 중 메일"]
    for secret in ("made-up-secret", "장애 중 메일", EMAIL, "fake-refresh"):
        assert secret not in caplog.text


def test_revoked_account_stops_retrying(client, me, google, clock):
    connect(client, me)
    google.valid.clear()
    clock[0] = 3600
    assert signal(client, google.latest + 7) == 204


def test_expired_history_restarts_from_now(client, me, google):
    connect(client, me)
    google.deliver("놓친 메일")
    google.expired = True
    assert signal(client, google.latest) == 204
    google.expired = False
    google.deliver("다음 메일")
    signal(client, google.latest)
    assert subjects(client, me) == ["다음 메일"]


def test_disconnecting_stops_signals_and_forgets_mail(client, me, google):
    connect(client, me)
    google.deliver("지울 메일")
    signal(client, google.latest)
    client.delete(CONNECT, headers=me)
    assert "stop" in google.calls
    assert web(client, me) == {"status": "not_connected", "mails": []}
    google.calls.clear()
    assert signal(client, google.latest + 7) == 204
    assert google.calls == []
    connect(client, me, "code-2")
    assert subjects(client, me) == []


def test_mail_is_forgotten_when_account_deletion_removes_the_row(client, me, google, mail, engine):
    connect(client, me)
    google.deliver("탈퇴한 사람의 메일")
    signal(client, google.latest)
    with engine.begin() as conn:
        conn.execute(connections.delete())
    mail.renew()
    assert not mail._recent and not mail._watched


@pytest.mark.parametrize("change", ["disconnect", "reconnect"])
def test_mail_read_while_the_connection_changes_is_thrown_away(client, me, google, mail, change):
    connect(client, me)
    google.deliver("늦은 메일")

    def interrupt():
        google.during_history = lambda: None
        if change == "disconnect":
            client.delete(CONNECT, headers=me)
        else:
            connect(client, me, "code-2")

    google.during_history = interrupt
    assert signal(client, google.latest) == 204
    assert not any(mail._recent.values())


def test_signals_during_a_read_are_merged_without_losing_mail(client, me, google, mail):
    connect(client, me)
    google.deliver("먼저")
    reading, release = threading.Event(), threading.Event()

    def pause():
        google.during_history = lambda: None
        reading.set()
        assert release.wait(5)

    google.during_history = pause
    first = threading.Thread(target=mail.receive, args=(EMAIL, google.latest))
    first.start()
    assert reading.wait(5)
    google.deliver("읽는 사이")
    assert signal(client, google.latest) == 204
    release.set()
    first.join(5)
    assert subjects(client, me) == ["읽는 사이", "먼저"]


def test_other_people_do_not_see_my_mail(client, me, google):
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    connect(client, me)
    google.deliver("내 메일")
    signal(client, google.latest)
    assert web(client, other) == {"status": "not_connected", "mails": []}
    assert subjects(client, me) == ["내 메일"]


def test_two_people_can_connect_the_same_mailbox(client, me, google):
    other = {"X-API-Key": issue(client, "dev2")["api_key"]}
    connect(client, me)
    connect(client, other, "code-2")
    google.deliver("같이 받는 메일")
    signal(client, google.latest)
    assert subjects(client, me) == subjects(client, other) == ["같이 받는 메일"]


def test_page_needs_a_web_login(client, me):
    assert client.get("/runs/gmail").status_code == 401
    assert client.get("/api/runs/gmail", headers=me).status_code in (404, 422)


def test_database_holds_no_address_or_subject(client, me, google, engine):
    connect(client, me)
    google.deliver("비밀 제목")
    signal(client, google.latest)
    stored = repr(tuple(row(engine)))
    assert EMAIL not in stored and "비밀 제목" not in stored
    assert len(row(engine).account_key) == 64


def test_watch_is_renewed_daily_and_reads_missed_mail(client, me, google, mail, clock):
    connect(client, me)
    google.calls.clear()
    mail.renew()
    assert google.calls == []
    google.deliver("신호가 오지 않은 메일")
    clock[0] = gmail_mail.RENEW_AFTER
    mail.renew()
    assert google.calls.count("watch") == 1
    assert subjects(client, me) == ["신호가 오지 않은 메일"]


def test_connecting_survives_a_failed_watch_and_retries(client, me, google, mail):
    google.gmail_down = True
    connect(client, me)
    assert web(client, me)["status"] == "waiting"
    google.gmail_down = False
    mail.renew()
    assert web(client, me)["status"] == "watching"


def test_restart_watches_existing_connections(proxy, client, me, google, mail):
    connect(client, me)
    mail._watched.clear()
    google.calls.clear()
    with shared_client(proxy):
        deadline = time.monotonic() + 5
        while "watch" not in google.calls and time.monotonic() < deadline:
            time.sleep(0.01)
    assert "watch" in google.calls


def test_server_without_settings_has_no_signal_path(proxy, engine):
    with shared_client(proxy) as client:
        me = {"X-API-Key": issue(client)["api_key"]}
        assert signal(client, 1) in (401, 403)
        assert web(client, me)["status"] == "unavailable"


@pytest.mark.parametrize(
    ("topic", "account"), [(TOPIC, ""), ("", ACCOUNT), ("mail", ACCOUNT), (TOPIC, "me@example.com")]
)
def test_wrong_settings_fail_at_start(monkeypatch, topic, account):
    monkeypatch.setenv("HEARTS_GMAIL_PUSH_TOPIC", topic)
    monkeypatch.setenv("HEARTS_GMAIL_PUSH_ACCOUNT", account)
    with pytest.raises(RuntimeError):
        gmail_mail.from_env(object(), None)


def test_signals_need_the_gmail_connection(monkeypatch):
    monkeypatch.setenv("HEARTS_GMAIL_PUSH_TOPIC", TOPIC)
    monkeypatch.setenv("HEARTS_GMAIL_PUSH_ACCOUNT", ACCOUNT)
    with pytest.raises(RuntimeError):
        gmail_mail.from_env(None, None)
