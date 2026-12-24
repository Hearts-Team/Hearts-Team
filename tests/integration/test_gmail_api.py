"""실제 Gmail API 어댑터. 네트워크 대신 가짜 응답으로 확인한다. 실제 메일과 토큰은 쓰지 않는다."""

import json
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
