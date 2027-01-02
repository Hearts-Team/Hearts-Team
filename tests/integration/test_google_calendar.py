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


def change(**overrides):
    from app.contracts import Action

    fields = {
        "operation_id": uuid4(),
        "task_id": uuid4(),
        "scope": SCOPE,
        "tool_name": "update_booking_calendar",
        "arguments": {
            "event_id": "dental",
            "changes": {"start": "2030-04-09T17:00:00+09:00", "end": "2030-04-09T18:00:00+09:00"},
        },
        "expected_revision": '"1"',
    }
    return Action(**(fields | overrides))


class Google:
    """일정 한 건의 가상 Google. 실제처럼 If-Match가 다르면 412로 거절한다."""

    def __init__(self):
        self.event = dict(DENTAL, description="가상 메모")
        self.puts = 0
        self.fail_put: Exception | int | None = None

    def __call__(self, request):
        if request.method == "GET":
            return httpx.Response(200, json=self.event)
        self.puts += 1
        if isinstance(self.fail_put, Exception):
            raise self.fail_put
        if isinstance(self.fail_put, int):
            return httpx.Response(self.fail_put)
        if request.headers.get("if-match") != self.event["etag"]:
            return httpx.Response(412)
        import json

        body = json.loads(request.content)
        self.event = body | {"etag": '"2"'}
        return httpx.Response(200, json=self.event)


def run(coro):
    return asyncio.run(coro)


def test_update_changes_only_with_approved_revision_and_reports_evidence():
    from app.contracts import ToolOutcome

    google = Google()
    result = run(calendar(google).update(change()))
    assert result.outcome == ToolOutcome.SUCCEEDED and google.puts == 1
    assert result.data == {
        "account_id": str(ACCOUNT),
        "event_id": "dental",
        "revision": '"2"',
        "start": "2030-04-09T17:00:00+09:00",
        "end": "2030-04-09T18:00:00+09:00",
    }
    # 제목·설명은 근거에 복사하지 않는다.
    assert "가상" not in str(result.data)


def test_update_does_not_overwrite_after_user_edit():
    from app.contracts import ToolOutcome

    google = Google()
    google.event["etag"] = '"5"'  # 승인 뒤 사용자가 다른 기기에서 바꿈
    result = run(calendar(google).update(change()))
    assert result.outcome == ToolOutcome.FAILED and google.puts == 0


def test_update_race_is_rejected_by_if_match():
    from app.contracts import ToolOutcome

    google = Google()
    original = google.__call__

    def racing(request):
        if request.method == "PUT":
            google.event["etag"] = '"9"'  # 읽은 뒤 쓰기 전에 바뀜
        return original(request)

    result = run(calendar(racing).update(change()))
    assert result.outcome == ToolOutcome.FAILED and google.puts == 1


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (httpx.ReadTimeout("lost"), "unknown"),
        (httpx.ConnectError("down"), "failed"),
        (503, "unknown"),
        (403, "failed"),
    ],
)
def test_update_never_resends(failure, outcome):
    google = Google()
    google.fail_put = failure
    result = run(calendar(google).update(change()))
    assert result.outcome == outcome and google.puts == 1


def test_update_rejects_unapproved_shapes_without_calling_google():
    from app.contracts import ToolOutcome

    def google(request):
        raise AssertionError("Google을 호출하면 안 됩니다.")

    for action in [
        change(expected_revision=None),
        change(arguments={"event_id": "../x", "changes": {}}),
        change(scope=Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())),
    ]:
        assert run(calendar(google).update(action)).outcome == ToolOutcome.FAILED


def test_verify_reads_only_and_judges():
    from app.contracts import Verdict

    google = Google()
    cal = calendar(google)
    action = change()
    assert run(cal.verify(action)).verdict == Verdict.NOT_APPLIED
    run(cal.update(action))
    check = run(cal.verify(action))
    assert check.verdict == Verdict.APPLIED and check.checked_at == NOW
    assert check.evidence["revision"] == '"2"' and check.evidence["event_id"] == "dental"
    assert check.evidence["marked"] is True
    # 적용 뒤 사용자가 19시로 다시 옮기면 승인한 시각과 달라 적용으로 단정하지 않는다.
    google.event["etag"] = '"3"'
    google.event["start"] = {"dateTime": "2030-04-09T19:00:00+09:00"}
    google.event["end"] = {"dateTime": "2030-04-09T20:00:00+09:00"}
    moved = run(cal.verify(action))
    assert moved.verdict == Verdict.UNKNOWN and moved.evidence["marked"] is True
    assert google.puts == 1


def test_update_marks_event_and_keeps_other_private_properties():
    import json

    google = Google()
    google.event["extendedProperties"] = {"private": {"other_app": "x"}, "shared": {"s": "1"}}
    sent = []
    original = google.__call__

    def capture(request):
        if request.method == "PUT":
            sent.append(json.loads(request.content))
        return original(request)

    action = change()
    run(calendar(capture).update(action))
    assert sent[0]["extendedProperties"] == {
        "private": {"other_app": "x", "hearts_operation_id": str(action.operation_id)},
        "shared": {"s": "1"},
    }


def test_verify_does_not_claim_a_change_someone_else_made_to_the_same_time():
    from app.contracts import Verdict

    google = Google()
    # Hearts가 보내기 전에 사용자가 다른 기기에서 똑같이 17~18시로 옮겼다.
    google.event["etag"] = '"7"'
    google.event["start"] = {"dateTime": "2030-04-09T17:00:00+09:00"}
    google.event["end"] = {"dateTime": "2030-04-09T18:00:00+09:00"}
    check = run(calendar(google).verify(change()))
    assert check.verdict == Verdict.UNKNOWN and check.evidence["marked"] is False


def test_verify_finds_change_applied_before_the_response_was_lost():
    from app.contracts import ToolOutcome, Verdict

    google = Google()
    original = google.__call__

    def lost_after_apply(request):
        response = original(request)
        if request.method == "PUT":
            raise httpx.ReadTimeout("lost")  # Google은 반영했지만 응답이 사라짐
        return response

    cal = calendar(lost_after_apply)
    action = change()
    assert run(cal.update(action)).outcome == ToolOutcome.UNKNOWN
    assert run(cal.verify(action)).verdict == Verdict.APPLIED
    # 다른 작업의 표식은 우리 적용으로 보지 않는다.
    assert run(cal.verify(change())).verdict == Verdict.UNKNOWN
    assert google.puts == 1


def test_create_is_not_supported():
    from app.contracts import ToolOutcome

    assert run(calendar(Google()).create(change())).outcome == ToolOutcome.FAILED


def test_list_ignores_widget_only_fields_and_cancellation_on_later_page():
    def google(request):
        fields = request.url.params["fields"]
        assert "etag" in fields and "nextPageToken" in fields
        assert all(name not in fields for name in ("location", "description", "attendees"))
        if "pageToken" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "items": [
                        DENTAL,
                        MEETING | {"location": "비공개 장소", "description": "비공개 메모"},
                    ],
                    "nextPageToken": "more",
                },
            )
        return httpx.Response(200, json={"items": [{"id": "dental", "status": "cancelled"}]})

    snapshot = read(calendar(google))
    assert [(row.event_id, row.revision) for row in snapshot.events] == [
        ("meeting", MEETING["etag"])
    ]
    assert "비공개" not in snapshot.model_dump_json()


@pytest.mark.parametrize(
    "page",
    [
        {"items": [DENTAL, {"id": "missing-end", "etag": "1"}]},
        {"items": [DENTAL | {"etag": None}]},
        {"items": [DENTAL | {"start": {"dateTime": "bad"}}]},
        {"items": None},
        {},
        {"kind": "calendar#event", "items": []},
        {"items": [DENTAL], "nextPageToken": 123},
    ],
)
def test_partial_calendar_is_not_available_for_booking(page):
    with pytest.raises(ResourceReadError) as error:
        read(calendar(lambda _: httpx.Response(200, json=page)))
    assert error.value.code == "incomplete"


@pytest.mark.parametrize("token", ["", "bad token", "invalid\nheader", None])
def test_invalid_access_is_rejected_before_sending(token):
    def google(request):
        raise AssertionError("Google을 호출하면 안 됩니다.")

    with pytest.raises(ResourceReadError) as error:
        read(calendar(google, {ACCOUNT: lambda: token}))
    assert error.value.code == "revoked"


def test_empty_google_collection_and_page_without_items_are_valid():
    pages = {
        None: {"kind": "calendar#events", "nextPageToken": "last"},
        "last": {"kind": "calendar#events"},
    }

    def google(request):
        assert "kind" in request.url.params["fields"]
        return httpx.Response(200, json=pages[request.url.params.get("pageToken")])

    assert read(calendar(google)).events == ()
