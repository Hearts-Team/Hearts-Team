"""Exercise the public tool through /runs with a scripted model and local sockets."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app.core.config import MAX_BROWSER_STEPS, MAX_MODEL_CALLS, MAX_TOOL_CALLS
from app.interaction.computer_use import agent, transport
from app.playground import app
from app.runtime import runs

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
        assert [t["name"] for t in config["tools"]] == ["get_schedule", "browser_use"]
        assert config["browser"] == {"max_steps": 10, "max_model_calls": 7, "timeout": 120}
        assert config["max_model_calls"] == MAX_MODEL_CALLS == 10
        assert config["max_tool_calls"] == MAX_TOOL_CALLS == 20
        assert MAX_BROWSER_STEPS == 10
        start_run = web_client.post(
            "/runs", json={"message": "월요일 일정과 https://example.com 확인"}
        )
        path = "/runs/" + start_run.json()["run_id"]
        events = web_client.get(path + "/events").text
        result = web_client.get(path + "?after=0").json()
        assert result["message"] == "웹 조회 완료"
        assert result["summary"]["tool_calls"] == 2
        assert result["summary"]["model_calls"] == 3
        assert result["frame"] == 1 and result["jpeg"] is None
        assert "private-frame" not in events and "private-frame" not in str(model.calls)
        assert model.calls[0][0] == ["get_schedule", "browser_use"]
        assert isinstance(model.calls[-1][-1], ToolMessage)
        assert "fixture text" in model.calls[-1][-1].text
    finally:
        web_client.portal.call(server.close)


def test_no_worker_for_mock_or_when_disabled(web_client, monkeypatch):
    model = Script(AIMessage(content="ok"), AIMessage(content="ok"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    for mode in ["mock", "bedrock"]:
        if mode == "bedrock":
            monkeypatch.delenv("HEARTS_BROWSER")
        run = web_client.post("/runs", json={"message": "hello", "mode": mode}).json()
        web_client.get("/runs/" + run["run_id"] + "/events")
    assert model.calls[0][0] == model.calls[2][0] == ["get_schedule"]


@pytest.mark.parametrize("failed", [True, False])
def test_planning_limit_and_partial_result(failed):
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
                if failed and len(actions) == 2:
                    data = {"error": "navigation_failed"}
                writer.write(json.dumps(data).encode() + b"\n")
                await writer.drain()
            writer.close()

        model = Script(*(tool("NextStep", action="scroll") for _ in range(10)))
        async with await asyncio.start_unix_server(worker, directory / "worker.sock"):
            result = await agent.browser_tool(
                lambda: model, task(), lambda *_: None, directory
            ).ainvoke({"target": "https://example.com"})
        evidence = json.loads(result)
        assert "notice" in evidence
        assert evidence["status"] == "partial"
        assert evidence["reason"] == ("navigation_failed" if failed else "model_limit")
        assert len(evidence["pages"]) == (1 if failed else 8)
        assert len(model.replies) == (9 if failed else 3)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        asyncio.run(scenario(Path(tmp)))
