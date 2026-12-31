"""Exercise the public tool through /runs with a scripted model and local sockets."""

import asyncio
import json
import os
import tempfile
from contextlib import nullcontext
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app.interaction.computer_use import agent, transport
from app.playground import app
from app.runtime import checkpoint, runs

from .test_preview import Script, task, tool


@pytest.fixture
def web_client(monkeypatch):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setenv("HEARTS_BROWSER", "1")
        monkeypatch.setattr(transport, "SOCKET_DIR", Path(tmp))
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
            yield client


def test_schedule_and_browser_share_one_loop(web_client, monkeypatch):
    monkeypatch.setattr(runs, "build_browser_model", lambda: pytest.fail("no judgment needed"))
    model = Script(
        tool("get_schedule", day="월요일"),
        tool("browser_use", target="https://example.com"),
        AIMessage(content="웹 조회 완료"),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def worker(reader, writer):
        action = json.loads(await reader.readline())
        assert action == {"action": "open", "url": "https://example.com"}
        page = dict(
            title="test",
            text="fixture text",
            url=action["url"],
            links=[],
            at_end=True,
            jpeg="private-frame",
        )
        writer.write(json.dumps(page).encode() + b"\n")
        await writer.drain()
        writer.close()

    async def start():
        return await asyncio.start_unix_server(worker, transport.SOCKET_DIR / "worker.sock")

    server = web_client.portal.call(start)
    try:
        config = web_client.get("/config").json()
        assert [t["name"] for t in config["tools"]] == [
            "get_schedule",
            "browser_use",
            "ask_user",
            "plan_task",
        ]
        assert config["browser"] == {"max_steps": 30, "max_model_calls": 20, "timeout": 120}
        assert config["max_model_calls"] == 22
        assert config["max_tool_calls"] == 20
        start_run = web_client.post(
            "/runs", json={"message": "월요일 일정과 https://example.com 확인"}
        )
        path = "/runs/" + start_run.json()["run_id"]
        events = web_client.get(path + "/events").text
        result = web_client.get(path + "?after=0").json()
        assert result["message"] == "웹 조회 완료"
        assert result["summary"]["tool_calls"] == 2
        assert result["summary"]["model_calls"] == 3
        records = [json.loads(s[6:]) for s in events.splitlines() if s.startswith("data: ")]
        assert [(e["tool_name"], e["tool_outcome"]) for e in records if "tool_outcome" in e] == [
            ("get_schedule", "succeeded"),
            ("browser_use", "succeeded"),
        ]
        assert "fixture text" not in events
        assert result["frame"] == 1 and result["jpeg"] is None
        assert "private-frame" not in events and "private-frame" not in str(model.calls)
        assert model.calls[0][0] == ["get_schedule", "browser_use", "ask_user", "plan_task"]
        assert isinstance(model.calls[-1][-1], ToolMessage)
        assert "fixture text" in model.calls[-1][-1].text
    finally:
        web_client.portal.call(server.close)


def test_unavailable_browser_returns_a_failed_lookup(web_client, monkeypatch):
    model = Script(
        tool("browser_use", target="https://example.com"), AIMessage(content="조회 불가")
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = web_client.post("/runs", json={"message": "https://example.com 확인"}).json()
    stream = web_client.get("/runs/" + run["run_id"] + "/events").text
    events = [json.loads(s[6:]) for s in stream.splitlines() if s.startswith("data: ")]
    assert [(e["event_type"], e["tool_outcome"]) for e in events if "tool_outcome" in e] == [
        ("tool_completed", "failed")
    ]
    assert json.loads(model.calls[-1][-1].text)["status"] == "failed"


def test_no_worker_for_mock_or_when_disabled(web_client, monkeypatch):
    model = Script(AIMessage(content="ok"), AIMessage(content="ok"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    for mode in ["mock", "bedrock"]:
        if mode == "bedrock":
            monkeypatch.delenv("HEARTS_BROWSER")
        run = web_client.post("/runs", json={"message": "hello", "mode": mode}).json()
        web_client.get("/runs/" + run["run_id"] + "/events")
    assert model.calls[0][0] == model.calls[2][0] == ["get_schedule", "ask_user", "plan_task"]


@pytest.mark.parametrize("resume", [False, True])
def test_unconfirmed_click_is_never_replayed(monkeypatch, resume, caplog):
    """Stop while waiting for a click. Only a fresh observation may cross a restart."""
    caplog.set_level("INFO", logger="uvicorn.error.hearts.events")
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    model = Script(tool("browser_use", target="https://example.com"), AIMessage(content="완료"))
    planner = Script(tool("NextStep", action="follow", index=0))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(runs, "build_browser_model", lambda: planner)
    sessions = []
    clicked = asyncio.Event()

    class Worker:
        def __init__(self):
            self.actions = []
            self.closed = False

        def write(self, request):
            self.actions.append(json.loads(request)["action"])

        async def drain(self):
            pass

        async def readline(self):
            if self.actions[-1] == "follow":
                clicked.set()
                await asyncio.Event().wait()
            page = dict(
                url="https://example.com",
                title="fixture",
                text="old observation" if len(sessions) == 1 else "new observation",
                links=["entry"] if len(sessions) == 1 else [],
                at_end=True,
                jpeg="private-frame",
            )
            return json.dumps(page).encode() + b"\n"

        def close(self):
            self.closed = True

        async def wait_closed(self):
            pass

    async def connect(*args, **kwargs):
        worker = Worker()
        sessions.append(worker)
        return worker, worker

    async def stop_during_click(storage):
        request = task()
        run = runs.Run(request.goal, "bedrock", request.scope, storage=storage)
        await asyncio.wait_for(clicked.wait(), 3)
        assert sessions[0].actions == ["open", "follow"]
        if not resume:
            await run.cancel()
            assert run.result.status == "cancelled"
            assert sessions[0].closed and len(sessions) == 1
            cancelled = [json.loads(e[6:]) for e in run.events if "tool_cancelled" in e]
            assert [e["tool_outcome"] for e in cancelled] == ["unknown"]
            return

        await run.suspend()
        assert sessions[0].closed
        saved = await run.storage.saver.aget_tuple({"configurable": {"thread_id": str(run.id)}})
        values = saved.checkpoint["channel_values"]
        step = values["step"]
        assert step["action"] == "follow" and step["steps"] == 2 and step["verified"] == 1
        assert step["model_calls"] == 1
        assert "private-frame" not in str(values) and "old observation" not in str(values)
        assert "index" not in step and "url" not in step
        return run.id

    async def scenario():
        memory = checkpoint.memory_storage()
        database = os.getenv("HEARTS_TEST_DATABASE_URL")
        if database:
            monkeypatch.setenv("RUNTIME_DATABASE_URL", database)

        def reopen():
            return checkpoint.open_storage() if database else nullcontext(memory)

        async with reopen() as storage:
            run_id = await stop_during_click(storage)
        if not resume:
            return
        async with reopen() as storage:
            restored = (await runs.restore_runs(storage, None))[run_id]
            await asyncio.wait_for(restored.worker, 3)
        assert restored.result.status == "completed"
        assert sessions[1].actions == ["open"] and sessions[1].closed
        assert "new observation" in model.calls[-1][-1].text
        assert restored.summary.model_calls == 2 and restored.summary.tool_calls == 1
        for name in ("tool_started", "tool_completed"):
            assert sum(name in event for event in restored.events) == 1
        complete = next(json.loads(e[6:]) for e in restored.events if "tool_completed" in e)
        assert complete["tool_outcome"] == "succeeded"
        assert not any("tool_cancelled" in event for event in restored.events)

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    asyncio.run(scenario())
    lines = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error.hearts.events"]
    events = [json.loads(line) for line in lines]
    tool_id = next(e["call_id"] for e in events if e["stage"] == "tool")
    actions = [e for e in events if e["stage"] == "action" and e["step"] == 2]
    assert [e["status"] for e in actions] == ["started", "cancelled"]
    assert all(e["parent_call_id"] == tool_id for e in actions)
    opened = [e["call_id"] for e in events if e["status"] == "reopened"]
    assert opened == ([tool_id] if resume else [])
    assert events[-1]["status"] == ("completed" if resume else "cancelled")
    for private in ("https://example.com", "private-frame", "old observation", "new observation"):
        assert private not in "".join(lines)


@pytest.mark.parametrize(
    ("reason", "steps", "decisions", "pages"),
    [
        ("navigation_failed", 2, 1, 1),
        ("model_limit", 21, 20, 21),
        ("step_limit", 30, 14, 15),
    ],
)
def test_planning_limit_and_partial_result(reason, steps, decisions, pages):
    async def scenario(directory):
        actions = []

        async def worker(reader, writer):
            while line := await reader.readline():
                actions.append(json.loads(line))
                data = dict(
                    title=str(len(actions)),
                    text="evidence",
                    links=["next"],
                    url="https://example.com",
                    at_end=False,
                    jpeg="",
                )
                if reason == "navigation_failed" and len(actions) == 2:
                    data = {"error": "navigation_failed"}
                elif reason == "step_limit" and len(actions) % 2:
                    # Every page needs a wait. Waiting uses a step without calling the model.
                    data["state"] = "loading"
                writer.write(json.dumps(data).encode() + b"\n")
                await writer.drain()
            writer.close()

        replies = [tool("NextStep", action="scroll") for _ in range(decisions + 1)]
        model = Script(*replies)
        async with await asyncio.start_unix_server(worker, directory / "worker.sock"):
            result = await agent.browser_tool(
                lambda: model, task(), lambda *_: None, directory
            ).ainvoke({"target": "https://example.com"})
        evidence = json.loads(result)
        assert "notice" in evidence
        assert evidence["status"] == "partial"
        assert evidence["reason"] == reason
        assert len(actions) == steps
        assert len(evidence["pages"]) == pages
        assert len(model.replies) == 1

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        asyncio.run(scenario(Path(tmp)))
