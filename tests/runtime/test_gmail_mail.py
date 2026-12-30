"""새 메일 신호. 실제 라우터와 인증을 거치고 Google과 KMS는 대역이다. 메일은 모두 지어낸 값이다."""

import base64
import json
import threading
import time

import httpx
import jwt
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import rsa

from app.integration import gmail_connection, gmail_mail
from app.integration.connections import ConnectionStore, TokenCipher, connections
from app.integration.connectors.gmail import API
from tests.integration.test_connections import FakeKms, error

from .api_helpers import HOST, issue, login, shared_client
from .test_gmail_connection import IOS, WEB, FakeGoogle

CONNECT = gmail_connection.PATH
PUSH = gmail_mail.PUSH_PATH
TOPIC = "projects/fake/topics/mail"
ACCOUNT = "push@fake.iam.gserviceaccount.com"
EMAIL = "tester@example.com"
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
