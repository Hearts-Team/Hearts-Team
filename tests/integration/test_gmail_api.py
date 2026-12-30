"""실제 Gmail API 어댑터. 네트워크 대신 가짜 응답으로 확인한다. 실제 메일과 토큰은 쓰지 않는다."""

import base64
import io
import json
import socket
import threading
import time
from uuid import uuid4

import httpx
import pytest

from app.contracts import Scope
from app.integration.collect import collect
from app.integration.connectors.gmail import GmailApi, GmailChanges, GmailError, HistoryExpired
from app.integration.oauth import Client, GoogleToken, OAuthError

RECEIVED = "1901930400000"  # 2030-04-08 02:10 UTC


def message(message_id, subject="면접 시간 변경 안내", sender="hr@example.com"):
    return {
        "id": message_id,
        "internalDate": RECEIVED,
        "payload": {
            "headers": [
                {"name": "Subject", "value": subject},
                {"name": "From", "value": sender},
            ]
        },
    }


class FakeGmail:
    """Gmail REST 응답 대역. 받은 요청을 기록한다."""

    def __init__(self, pages=None, messages=None, status=None):
        self.pages = pages or [{"historyId": "500"}]
        self.messages = messages or {}
        self.status = status or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        if path in self.status:
            return httpx.Response(self.status[path], text="secret mail subject")
        if path == "profile":
            return httpx.Response(200, json={"historyId": "100"})
        if path == "history":
            index = int(request.url.params.get("pageToken", "0"))
            return httpx.Response(200, json=self.pages[index])
        message_id = path.removeprefix("messages/")
        if message_id in self.messages:
            return httpx.Response(200, json=self.messages[message_id])
        return httpx.Response(404)


def api(fake):
    return GmailApi(lambda: "access", httpx.Client(transport=httpx.MockTransport(fake)))


@pytest.fixture
def scope():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


def test_new_inbox_mail_becomes_event_with_headers_only(scope):
    fake = FakeGmail(
        pages=[{"history": [{"id": "120", "messagesAdded": [{"message": {"id": "m1"}}]}]}],
        messages={"m1": message("m1")},
    )
    events, cursor = collect(GmailChanges(api(fake)), scope, "100")

    assert [e.payload for e in events] == [
        {"subject": "면접 시간 변경 안내", "from": "hr@example.com"}
    ]
    assert events[0].resource_id == "m1"
    assert events[0].revision == "120"
    assert cursor == "120"

    history, read = fake.requests
    assert history.url.params["labelId"] == "INBOX"
    assert history.url.params["historyTypes"] == "messageAdded"
    # 본문을 받지 않고 제목과 보낸 사람 머리글만 요청한다.
    assert read.url.params["format"] == "metadata"
    assert read.url.params.get_list("metadataHeaders") == ["Subject", "From"]
    assert history.headers["Authorization"] == "Bearer access"


def part(text, mime="text/plain", **fields):
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    return {"mimeType": mime, "body": {"data": data}, **fields}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (part("본문입니다."), "본문입니다."),
        (
            part("<style>a{}</style><b>일정</b> &amp; 장소<script>숨김</script>", "text/html"),
            "일정\n& 장소",
        ),
        (
            {"parts": [{"parts": [part("글"), part("<b>중복</b>", "text/html")]}, part("덧붙임")]},
            "글\n덧붙임",
        ),
        (
            {
                "parts": [
                    part("첨부", filename="memo.txt"),
                    {"filename": "mail.eml", "parts": [part("다른 메일")]},
                    part("첨부2", headers=[{"name": "Content-Disposition", "value": "attachment"}]),
                    part("<b>본문</b>", "text/html"),
                ]
            },
            "본문",
        ),
    ],
)
def test_body_reads_text_without_attachments(payload, expected):
    fake = FakeGmail(messages={"m1": {"payload": payload}})
    assert api(fake).body("m1") == expected
    assert fake.requests[0].url.params["format"] == "full"


def test_follows_every_page(scope):
    fake = FakeGmail(
        pages=[
            {
                "history": [{"id": "110", "messagesAdded": [{"message": {"id": "m1"}}]}],
                "nextPageToken": "1",
            },
            {"history": [{"id": "130", "messagesAdded": [{"message": {"id": "m2"}}]}]},
        ],
        messages={"m1": message("m1"), "m2": message("m2")},
    )
    events, cursor = collect(GmailChanges(api(fake)), scope, "100")
    assert [e.resource_id for e in events] == ["m1", "m2"]
    assert cursor == "130"


def test_skips_mail_deleted_before_reading(scope):
    fake = FakeGmail(
        pages=[{"history": [{"id": "120", "messagesAdded": [{"message": {"id": "gone"}}]}]}]
    )
    events, cursor = collect(GmailChanges(api(fake)), scope, "100")
    assert events == []
    assert cursor == "120"


def test_cursor_moves_forward_without_new_mail(scope):
    """새 메일이 없어도 cursor가 낡지 않게 Gmail의 현재 위치로 옮긴다."""
    events, cursor = collect(
        GmailChanges(api(FakeGmail(pages=[{"historyId": "500"}]))), scope, "100"
    )
    assert events == []
    assert cursor == "500"


def test_first_connection_starts_from_now(scope):
    events, cursor = collect(GmailChanges(api(FakeGmail())), scope, None)
    assert events == []
    assert cursor == "100"


def test_expired_cursor_is_reported():
    with pytest.raises(HistoryExpired):
        api(FakeGmail(status={"history": 404})).history(1)


def test_errors_do_not_include_response_body():
    with pytest.raises(GmailError) as error:
        api(FakeGmail(status={"profile": 500})).latest_history_id()
    assert "secret" not in str(error.value)
    assert "500" in str(error.value)


def token_server(responses):
    calls = []

    def handler(request):
        calls.append(dict(httpx.QueryParams(request.content.decode())))
        return responses.pop(0)

    return calls, httpx.Client(transport=httpx.MockTransport(handler))


CLIENT = Client(
    client_id="client.apps.example",
    client_secret="client-secret",
    auth_uri="https://accounts.example/auth",
    token_uri="https://oauth.example/token",
)


def test_access_token_is_reused_until_it_expires():
    clock = [0.0]
    calls, http = token_server(
        [
            httpx.Response(200, json={"access_token": "a1", "expires_in": 3600}),
            httpx.Response(200, json={"access_token": "a2", "expires_in": 3600}),
        ]
    )
    token = GoogleToken(CLIENT, "refresh", http, now=lambda: clock[0])

    assert token() == "a1"
    assert token() == "a1"
    clock[0] = 3600
    assert token() == "a2"
    assert len(calls) == 2
    assert calls[0]["grant_type"] == "refresh_token"


def test_token_errors_and_repr_hide_secrets():
    _, http = token_server([httpx.Response(400, text="refresh-secret invalid")])
    token = GoogleToken(CLIENT, "refresh-secret", http)
    with pytest.raises(OAuthError) as error:
        token()
    assert "refresh-secret" not in str(error.value)
    assert "secret" not in repr(token)
    assert "client-secret" not in repr(CLIENT)


def test_desktop_client_file_is_required(tmp_path):
    with pytest.raises(OAuthError):
        Client.load(tmp_path / "missing.json")
    web = tmp_path / "web.json"
    web.write_text(json.dumps({"web": {}}))
    with pytest.raises(OAuthError):
        Client.load(web)


def test_run_local_keeps_cursor_when_printing_fails(tmp_path):
    """출력에 실패하면 위치를 옮기지 않아 다음 실행에서 같은 메일을 다시 본다."""
    from app.integration.connectors.gmail import run_local
    from mocks.integration import FakeMailbox

    box = FakeMailbox()
    cursor_file = tmp_path / "cursor.txt"
    run_local(box, cursor_file, io.StringIO())
    before = cursor_file.read_text()
    box.deliver("m1", "제목 🎉", "a@example.com", int(RECEIVED))

    class Cp949(io.StringIO):
        def write(self, text):
            text.encode("cp949")
            return super().write(text)

    with pytest.raises(UnicodeEncodeError):
        run_local(box, cursor_file, Cp949())
    assert cursor_file.read_text() == before


def test_run_local_explains_expired_cursor(tmp_path):
    from app.integration.connectors.gmail import run_local

    cursor_file = tmp_path / "cursor.txt"
    cursor_file.write_text("1")
    with pytest.raises(HistoryExpired) as error:
        run_local(api(FakeGmail(status={"history": 404})), cursor_file, io.StringIO())
    assert str(cursor_file) in str(error.value)
    assert cursor_file.read_text() == "1"


def callback_server():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    return server, f"http://127.0.0.1:{server.server_port}"


def wait_in_background(server, timeout):
    from app.integration.oauth import _wait_for_code

    result = {}

    def run():
        try:
            result["code"] = _wait_for_code(server, "s1", timeout)
        except OAuthError as error:
            result["error"] = str(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result


def test_login_ignores_favicon_before_callback():
    server, url = callback_server()
    thread, result = wait_in_background(server, 10)
    with httpx.Client() as http:
        assert http.get(f"{url}/favicon.ico").status_code == 404
        http.get(f"{url}/?state=s1&code=c1")
    thread.join(10)
    server.server_close()
    assert result == {"code": "c1"}


def test_login_is_not_stuck_by_idle_connection(monkeypatch):
    monkeypatch.setattr("app.integration.oauth.REQUEST_TIMEOUT", 0.3)
    server, url = callback_server()
    thread, result = wait_in_background(server, 1)
    idle = socket.create_connection(server.server_address)
    started = time.monotonic()
    thread.join(5)
    idle.close()
    server.server_close()
    assert not thread.is_alive()
    assert time.monotonic() - started < 5
    assert "시간이 지났습니다" in result["error"]
