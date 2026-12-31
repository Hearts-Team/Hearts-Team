"""제공자 실패가 최종 도구 결과로 덮이지 않고, 전송 내용은 남지 않는다."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.contracts import ToolOutcome, Verdict
from app.contracts.operations import ResourceReadError
from app.core.usage import UsageTracker, using
from app.integration.connectors import public_data, schedule, search
from app.integration.tool_registry import catalog

from .test_google_calendar import SCOPE, Google, calendar, change, read


@pytest.fixture
def attempts():
    tracker = UsageTracker()
    events = []

    def collect(kind, *, parent_call_id, duration_ms, **data):
        assert kind == "api" and parent_call_id == tracker.log.call_id("tool", 1)
        assert type(duration_ms) is int and duration_ms >= 0
        events.append(data)

    tracker.record = collect
    with using(tracker), tracker.log.call("tool", 1):
        yield events
    assert "fixture-" not in str(events)


@pytest.mark.parametrize(
    "first,reason,status",
    [
        (httpx.ReadTimeout("fixture-timeout"), "timeout", None),
        (httpx.ConnectError("fixture-network"), "network_error", None),
        (httpx.Response(429, text="fixture-error"), "http_error", 429),
        (httpx.Response(200, text="fixture-bad-json"), "parse_error", 200),
        (httpx.Response(200, json={"error": "fixture-provider"}), "provider_error", 200),
    ],
)
def test_fallback_keeps_each_search_attempt(monkeypatch, attempts, first, reason, status):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    monkeypatch.setenv("EXA_API_KEY", "fixture-exa")
    ok = httpx.Response(200, json={"results": [{"url": "https://example.org/fixture-result"}]})
    send = AsyncMock(side_effect=[first, ok])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert asyncio.run(search.search("fixture-query"))[0].url.endswith("fixture-result")
    assert attempts == [
        {
            "name": "tavily",
            "op": "search",
            "status": "failed",
            "by": "external",
            "reason": reason,
            **({"http_status": status} if status else {}),
        },
        {
            "name": "exa",
            "op": "search",
            "by": "external",
            "status": "succeeded",
            "http_status": 200,
        },
    ]


def test_empty_search_is_not_retried_and_unbound_calls_leave_no_record(monkeypatch, attempts):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    monkeypatch.setenv("EXA_API_KEY", "fixture-exa")
    send = AsyncMock(side_effect=[httpx.Response(200, json={"results": []}) for _ in range(2)])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with using(None):
        assert asyncio.run(search.search("fixture-unbound")) == []
    assert attempts == []
    assert asyncio.run(search.search("fixture-empty")) == []
    assert [(e["name"], e["status"]) for e in attempts] == [("tavily", "empty")]


@pytest.mark.parametrize(
    "http_status,body,outcome,status,reason",
    [
        (503, b"fixture-http", ToolOutcome.FAILED, "failed", "http_error"),
        (200, b"fixture-json", ToolOutcome.FAILED, "failed", "parse_error"),
        (
            200,
            b'{"header":{"resultCode":"fixture-failure"}}',
            ToolOutcome.FAILED,
            "failed",
            "provider_error",
        ),
        (200, b'{"header":{"resultCode":"03"}}', ToolOutcome.UNKNOWN, "empty", None),
        (200, b'{"floor":"fixture-floor"}', ToolOutcome.SUCCEEDED, "succeeded", None),
    ],
)
def test_public_attempt_starts_only_after_validation(
    monkeypatch, attempts, http_status, body, outcome, status, reason
):
    item = catalog()["kr_icn_parking"]
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-key")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", item["source"]["id"])
    client = MagicMock()
    monkeypatch.setattr(public_data, "HTTPSConnection", client)
    response = client.return_value.getresponse.return_value.__enter__.return_value
    response.status = http_status
    response.read.return_value = body
    invalid = {**item, "request": {**item["request"], "url": "https://example.org/fixture-path"}}
    assert asyncio.run(public_data.lookup(invalid, {}))[1] == ToolOutcome.FAILED
    client.assert_not_called()
    assert asyncio.run(public_data.lookup(item, {}))[1] == outcome
    assert attempts == [
        {
            "name": "public_data",
            "op": "lookup",
            "by": "external",
            "status": status,
            "http_status": http_status,
            **({"reason": reason} if reason else {}),
        }
    ]


def test_schedule_read_error_is_not_an_empty_day(monkeypatch, attempts):
    agenda = MagicMock()
    agenda.return_value.entries = AsyncMock(side_effect=[ResourceReadError("unavailable"), []])
    monkeypatch.setattr(schedule, "Agenda", agenda)
    tool = schedule.schedule_tool(MagicMock(), SCOPE)
    call = {"type": "tool_call", "name": tool.name, "id": "fixture-id", "args": {"day": "오늘"}}
    assert asyncio.run(tool.ainvoke(call)).artifact == ToolOutcome.FAILED
    assert asyncio.run(tool.ainvoke(call)).artifact == ToolOutcome.SUCCEEDED
    assert attempts == [
        {
            "name": "hearts_agenda",
            "op": "list",
            "by": "server",
            "status": "failed",
            "reason": "provider_error",
        },
        {"name": "hearts_agenda", "op": "list", "by": "server", "status": "empty"},
    ]


def test_calendar_partial_read_preserves_page_failure(attempts):
    def page(request):
        if "pageToken" in request.url.params:
            raise httpx.ReadTimeout("fixture-timeout")
        return httpx.Response(200, json={"items": [], "nextPageToken": "fixture-next"})

    with pytest.raises(ResourceReadError, match="unavailable"):
        read(calendar(page))
    assert [(e["status"], e.get("reason"), e.get("http_status")) for e in attempts] == [
        ("empty", None, 200),
        ("failed", "timeout", None),
    ]


def test_lost_calendar_write_response_still_requires_verification(attempts):
    google = Google()
    google.fail_put = httpx.ReadTimeout("fixture-lost")
    cal = calendar(google)
    action = change()
    assert asyncio.run(cal.update(action)).outcome == ToolOutcome.UNKNOWN
    assert asyncio.run(cal.verify(action)).verdict == Verdict.NOT_APPLIED
    assert google.puts == 1
    assert [(e["op"], e["status"], e.get("reason")) for e in attempts] == [
        ("read", "succeeded", None),
        ("update", "failed", "timeout"),
        ("verify", "succeeded", None),
    ]
