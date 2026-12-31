"""Inspect only the new consented diagnostics, not the model or tool transcripts."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from app.contracts.interfaces import ToolSpec
from app.interaction.computer_use.agent import browser_spec
from app.runtime import AgentRuntime
from app.runtime.trace import RunTrace
from tests.runtime.run_helpers import read_pages

from .test_preview import Script, task, tool
from .test_recovery import FORM, GOAL, URL, page


@pytest.fixture
def session(monkeypatch):
    request = task().model_copy(update={"goal": GOAL})
    trace = RunTrace(request, None)
    rows, sent = [], []

    def record(kind, **data):
        if kind in ("browser", "refused"):
            rows.append((kind, data))

    trace.usage.record = record
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    writer.write.side_effect = lambda line: sent.append(json.loads(line))

    def run(responses, *choices, call=None, cancel_after_send=False):
        reader = AsyncMock()
        reader.readline.side_effect = [
            json.dumps(item).encode() if isinstance(item, dict) else item for item in responses
        ]
        monkeypatch.setattr(
            asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer))
        )
        planner = Script(*choices)
        model = Script(call or tool("browser_use", target=URL), AIMessage(content="완료"))
        runtime = AgentRuntime(
            model,
            tools=[
                browser_spec(lambda: planner, request, Mock()),
                ToolSpec(tool=read_pages, needs_approval=False),
            ],
        )

        async def execute():
            if cancel_after_send:
                parent = asyncio.current_task()

                async def wait_for_worker():
                    parent.cancel()
                    await asyncio.Future()

                reader.readline.side_effect = wait_for_worker
            await runtime.run(request, trace=trace)

        asyncio.run(execute())
        return planner

    return run, rows, sent


def test_worker_commands_and_unfiltered_observations_are_paired_without_values(session):
    run, rows, sent = session
    first = page(controls=[FORM[0], *[{"name": "hidden-control"}] * 9])
    first.update(links=["hidden-link"], text="hidden-text", jpeg="hidden-image")
    planner = run(
        [{"queue": "waiting"}, {"queue": "acquired"}, first, page("loading"), page("empty")],
        tool("NextStep", action="fill", index=0, value="연필"),
    )
    assert [command["action"] for command in sent] == ["open", "fill", "wait"]
    assert sent[1]["value"] == "연필" and "hidden-control" not in str(planner.calls)
    events = [data for kind, data in rows if kind == "browser"]
    assert [(e["step"], e["status"], e.get("op")) for e in events] == [
        (1, "sent", "open"),
        (1, "observed", "open"),
        (2, "sent", "fill"),
        (2, "observed", "fill"),
        (3, "sent", "wait"),
        (3, "observed", "wait"),
        (3, "stopped", None),
    ]
    assert [e["by"] for e in events if e["status"] == "sent"] == ["server", "model", "server"]
    assert events[1]["controls"] == 10 and events[1]["links"] == 1
    assert events[2]["index"] == 0
    assert [e["state"] for e in events if "state" in e] == ["ready", "loading", "empty"]
    assert events[-1].get("reason") is None
    for private in (URL, "hidden-", "연필", "상품 검색"):
        assert private not in str(rows)


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"error": "site_blocked"}, "site_blocked"),
        ({"error": "hidden-error"}, "navigation_failed"),
        (page("hidden-state"), "unverified"),
        (page(), "invalid_action"),
    ],
)
def test_validation_or_worker_failure_stops_without_inventing_an_action(session, response, reason):
    run, rows, sent = session
    run([response], tool("NextStep", action="follow", index=2))
    assert sent == [{"action": "open", "url": URL}]
    assert rows[-1][0] == "browser" and rows[-1][1]["status"] == "stopped"
    assert rows[-1][1]["reason"] == reason
    if "error" in response:
        assert rows[1][1]["status"] == "error" and rows[1][1]["reason"] == reason
    assert "hidden-" not in str(rows)


def test_recovered_worker_error_is_not_the_stop_reason(session):
    run, rows, sent = session
    first = dict(page(controls=[]), links=["hidden-link"])
    other = dict(first, links=["hidden-alternative"])
    run(
        [first, {"error": "http_error"}, other, page(controls=[])],
        tool("NextStep", action="follow", index=0),
        tool("NextStep", action="follow", index=0),
    )
    assert [action["action"] for action in sent] == ["open", "follow", "back", "follow"]
    assert rows[3][1]["reason"] == "http_error"
    assert rows[4][1]["op"] == "back" and rows[4][1]["by"] == "server"
    assert rows[-1][1]["status"] == "stopped" and rows[-1][1].get("reason") is None


def test_target_rejected_before_the_first_worker_step(session):
    run, rows, sent = session
    run([], call=tool("browser_use", target="file:///hidden-target"))
    assert not sent
    assert rows == [
        ("browser", {"status": "stopped", "by": "server", "step": 0, "reason": "invalid_target"})
    ]


def test_cancelled_action_has_no_observation(session):
    run, rows, sent = session
    with pytest.raises(asyncio.CancelledError):
        run([], cancel_after_send=True)
    assert len(sent) == 1
    assert [data["status"] for kind, data in rows if kind == "browser"] == ["sent", "stopped"]
    assert rows[-1][1]["reason"] == "cancelled"


@pytest.mark.parametrize("name", ["browser_use", "read_pages"])
def test_invalid_tool_arguments_never_reach_a_worker_or_the_refusal_row(session, name):
    run, rows, sent = session
    run([], call=tool(name, hidden="hidden-argument"))
    assert not sent
    assert rows == [("refused", {"name": name, "reason": "invalid_arguments", "by": "server"})]
