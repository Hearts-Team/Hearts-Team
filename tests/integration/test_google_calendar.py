"""Google Calendar 조회를 가상 응답으로 확인한다. 실제 Google에는 접속하지 않는다."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from app.contracts import Scope
from app.contracts.notification import TimeWindow
from app.contracts.operations import ResourceReadError
from app.integration.connectors.google_calendar import EVENTS, GoogleCalendar

ACCOUNT = uuid4()
SCOPE = Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=ACCOUNT)
PERIOD = TimeWindow(
    start=datetime.fromisoformat("2030-04-09T00:00:00+09:00"),
    end=datetime.fromisoformat("2030-04-10T00:00:00+09:00"),
)
NOW = datetime(2030, 4, 8, 1, tzinfo=UTC)
DENTAL = {
    "id": "dental",
    "etag": '"1"',
    "summary": "가상치과",
    "start": {"dateTime": "2030-04-09T15:00:00+09:00"},
    "end": {"dateTime": "2030-04-09T16:00:00+09:00"},
}
MEETING = {
    "id": "meeting",
    "etag": '"7"',
    "summary": "팀 회의",
    "start": {"dateTime": "2030-04-09T15:30:00+09:00"},
    "end": {"dateTime": "2030-04-09T16:30:00+09:00"},
}


def calendar(handler, accounts=None):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GoogleCalendar(accounts or {ACCOUNT: lambda: "token"}, http=http, now=lambda: NOW)


def read(cal, scope=SCOPE):
    return asyncio.run(cal.list_events(scope, PERIOD))


def test_reads_events_with_revision_and_period():
    seen = []

    def google(request):
        seen.append(request)
        return httpx.Response(200, json={"items": [DENTAL, MEETING]})

    snapshot = read(calendar(google))
    assert [(e.event_id, e.revision, e.title) for e in snapshot.events] == [
        ("dental", '"1"', "가상치과"),
        ("meeting", '"7"', "팀 회의"),
    ]
    assert snapshot.account_id == ACCOUNT and snapshot.synced_at == NOW
    request = seen[0]
    assert str(request.url).startswith(EVENTS)
    assert request.headers["authorization"] == "Bearer token"
    assert request.url.params["singleEvents"] == "true"
    assert request.url.params["timeMin"] == PERIOD.start.isoformat()


def test_follows_pages_and_skips_cancelled_and_all_day_is_local_midnight():
    pages = {
        None: {"items": [DENTAL], "nextPageToken": "p2"},
        "p2": {
            "items": [
                {"id": "gone", "etag": '"2"', "status": "cancelled"},
                {
                    "id": "holiday",
                    "etag": '"3"',
                    "start": {"date": "2030-04-09"},
                    "end": {"date": "2030-04-10"},
                },
            ]
        },
    }

    snapshot = read(
        calendar(lambda r: httpx.Response(200, json=pages[r.url.params.get("pageToken")]))
    )
    assert [e.event_id for e in snapshot.events] == ["dental", "holiday"]
    holiday = snapshot.events[1]
    assert holiday.title == "(제목 없음)"
    assert holiday.window.start == PERIOD.start and holiday.window.end == PERIOD.end


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "revoked"), (403, "revoked"), (404, "not_found"), (500, "unavailable")],
)
def test_failure_is_not_an_empty_calendar(status, code):
    with pytest.raises(ResourceReadError) as error:
        read(calendar(lambda r: httpx.Response(status, json={"error": "가상치과 비밀"})))
    assert error.value.code == code
    assert "가상치과" not in str(error.value)


def test_endless_pages_are_incomplete():
    with pytest.raises(ResourceReadError) as error:
        read(calendar(lambda r: httpx.Response(200, json={"items": [], "nextPageToken": "again"})))
    assert error.value.code == "incomplete"


def test_unknown_account_and_broken_token_do_not_call_google():
    def google(request):
        raise AssertionError("Google을 호출하면 안 됩니다.")

    with pytest.raises(ResourceReadError) as error:
        read(calendar(google), Scope(user_id=uuid4(), assistant_id=uuid4()))
    assert error.value.code == "not_found"

    def broken():
        raise RuntimeError("refresh-token-secret")

    with pytest.raises(ResourceReadError) as error:
        read(calendar(google, {ACCOUNT: broken}))
    assert error.value.code == "revoked"
    assert "secret" not in str(error.value)
