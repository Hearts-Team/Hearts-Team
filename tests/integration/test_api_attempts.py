"""제공자 실패가 최종 도구 결과로 덮이지 않고, 전송 내용은 남지 않는다."""

import asyncio
from threading import Event
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.contracts import ToolOutcome, Verdict
from app.contracts.operations import ResourceReadError
from app.core.usage import UsageTracker, active_usage, using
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


def waits(run_logs, stage):
    records = run_logs()
    assert "fixture-" not in str(records)
    rows = [row for row in records if row["stage"].endswith("_api_wait")]
    if tracker := active_usage.get():
        assert {row["parent_call_id"] for row in rows} == {str(tracker.log.call_id("tool", 1))}
    assert len(rows) % 2 == 0
    assert len({row["call_id"] for row in rows}) == len(rows) // 2
    for start, end in zip(rows[::2], rows[1::2], strict=True):
        assert start["stage"] == end["stage"] == stage
        assert start["call_id"] == end["call_id"]
        assert start["status"] == "started" and end["duration_ms"] >= 0
    return [row["status"] for row in rows[1::2]]


@pytest.fixture
def search_http(monkeypatch):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    monkeypatch.setenv("EXA_API_KEY", "fixture-exa")
    send = AsyncMock()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return send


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
def test_fallback_keeps_each_search_attempt(search_http, attempts, first, reason, status, run_logs):
    ok = httpx.Response(200, json={"results": [{"url": "https://example.org/fixture-result"}]})
    search_http.side_effect = [first, ok]
    assert asyncio.run(search.search("fixture-query"))[0].url.endswith("fixture-result")
    # 응답 수신 뒤에 발생한 JSON 검증 오류는 전송 대기 실패로 세지 않는다.
    assert waits(run_logs, "search_api_wait") == [
        "completed" if status == 200 else "failed",
        "completed",
    ]
    assert run_logs()[1].get("error_code") == {
        "timeout": "TIMEOUT",
        "network_error": "API_NETWORK_ERROR",
        "http_error": "API_HTTP_ERROR",
    }.get(reason)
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


def test_empty_search_is_not_retried_and_unbound_calls_leave_no_record(
    search_http, attempts, run_logs
):
    search_http.side_effect = [httpx.Response(200, json={"results": []}) for _ in range(2)]
    with using(None):
        assert asyncio.run(search.search("fixture-unbound")) == []
    assert attempts == [] and not run_logs()
    assert asyncio.run(search.search("fixture-empty")) == []
    assert waits(run_logs, "search_api_wait") == ["completed"]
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
    monkeypatch, attempts, http_status, body, outcome, status, reason, run_logs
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
    assert not run_logs()
    assert asyncio.run(public_data.lookup(item, {}))[1] == outcome
    assert waits(run_logs, "public_api_wait") == ["failed" if reason else "completed"]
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


def test_schedule_read_error_is_not_an_empty_day(monkeypatch, attempts, run_logs):
    agenda = MagicMock()
    agenda.return_value.entries = AsyncMock(side_effect=[ResourceReadError("unavailable"), []])
    monkeypatch.setattr(schedule, "Agenda", agenda)
    tool = schedule.schedule_tool(MagicMock(), SCOPE)
    call = {"type": "tool_call", "name": tool.name, "id": "fixture-id", "args": {"day": "오늘"}}
    assert asyncio.run(tool.ainvoke(call)).artifact == ToolOutcome.FAILED
    assert asyncio.run(tool.ainvoke(call)).artifact == ToolOutcome.SUCCEEDED
    assert not any(row["stage"].endswith("_api_wait") for row in run_logs())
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


def test_calendar_partial_read_preserves_page_failure(attempts, run_logs):
    def page(request):
        if "pageToken" in request.url.params:
            raise httpx.ReadTimeout("fixture-timeout")
        return httpx.Response(200, json={"items": [], "nextPageToken": "fixture-next"})

    with pytest.raises(ResourceReadError, match="unavailable"):
        read(calendar(page))
    assert waits(run_logs, "calendar_api_wait") == ["completed", "failed"]
    assert [(e["status"], e.get("reason"), e.get("http_status")) for e in attempts] == [
        ("empty", None, 200),
        ("failed", "timeout", None),
    ]


def test_lost_calendar_write_response_still_requires_verification(attempts, run_logs):
    google = Google()
    google.fail_put = httpx.ReadTimeout("fixture-lost")
    cal = calendar(google)
    action = change()
    assert asyncio.run(cal.update(action)).outcome == ToolOutcome.UNKNOWN
    assert asyncio.run(cal.verify(action)).verdict == Verdict.NOT_APPLIED
    assert google.puts == 1
    assert waits(run_logs, "calendar_api_wait") == ["completed", "failed", "completed"]
    assert [(e["op"], e["status"], e.get("reason")) for e in attempts] == [
        ("read", "succeeded", None),
        ("update", "failed", "timeout"),
        ("verify", "succeeded", None),
    ]


@pytest.mark.parametrize("expired", [False, True])
def test_search_wait_distinguishes_deadline_from_cancellation(
    search_http, monkeypatch, run_logs, expired
):
    monkeypatch.delenv("EXA_API_KEY")

    async def scenario():
        entered = asyncio.Event()

        async def blocked(*args):
            entered.set()
            await asyncio.Event().wait()

        search_http.side_effect = blocked
        with using(UsageTracker()):
            deadline = asyncio.timeout(None)
            timeout = asyncio.timeout
            monkeypatch.setattr(
                search.asyncio,
                "timeout",
                lambda seconds: deadline if seconds == 6 else timeout(seconds),
            )
            task = asyncio.create_task(search.search("fixture-query"))
            await entered.wait()
            if expired:
                deadline.reschedule(asyncio.get_running_loop().time())
                assert await task is None
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert waits(run_logs, "search_api_wait") == ["failed" if expired else "cancelled"]
        if expired:
            assert run_logs()[-1]["error_code"] == "TIMEOUT"
        assert search_http.await_count == 1
        assert "fixture-" not in str(run_logs())

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_late_public_response_does_not_close_cancelled_wait_twice(monkeypatch, attempts, run_logs):
    item = catalog()["kr_icn_parking"]
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-key")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", item["source"]["id"])
    release = Event()

    async def scenario():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def request(*args, attempt, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            attempt.http_status = 200
            return {"floor": "fixture-late"}

        monkeypatch.setattr(public_data, "_get", request)
        task = asyncio.create_task(public_data.lookup(item, {}))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert waits(run_logs, "public_api_wait") == ["cancelled"]
        finally:
            release.set()

    # asyncio.run이 작업 스레드까지 정리한 뒤에도 호출 하나로 남아야 한다.
    asyncio.run(scenario())
    assert waits(run_logs, "public_api_wait") == ["cancelled"]
    assert [event["reason"] for event in attempts] == ["cancelled"]
