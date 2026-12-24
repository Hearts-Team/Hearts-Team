import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app.interaction.web_search import search_tool
from app.playground import app
from app.runtime import runs

from .computer_use.test_preview import Script, tool


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", "fixture-only")
    mock = AsyncMock()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    return mock


@pytest.mark.parametrize("browser", [False, True])
def test_public_search_through_agent(send, monkeypatch, browser):
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    query = "용인 미용실"
    model = Script(
        tool("web_search", query=query), AIMessage(content="검색 완료"), AIMessage(content="ok")
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(
        200,
        json={
            "results": [
                {"url": "https://example.org/a", "title": "예시", "highlights": ["가" * 500]},
                {"url": "javascript:alert(1)"},
            ],
            "metadata": "ignored",
        },
    )
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        # 도구 등록만 확인하고 실제 브라우저 소켓은 열지 않는다.
        if browser:
            monkeypatch.setenv("HEARTS_BROWSER", "1")
        config = client.get("/config").json()
        names = ["get_schedule", "web_search"] + (["browser_use"] if browser else [])
        assert [item["name"] for item in config["tools"]] == names
        for mode in ("bedrock", "mock"):
            run = client.post("/runs", json={"message": query + " 추천해줘", "mode": mode}).json()
            events = client.get("/runs/" + run["run_id"] + "/events").text
            assert "fixture-only" not in events
    assert model.calls[0][0] == names
    assert model.calls[3][0] == ["get_schedule"]
    assert "fixture-only" not in str((model.calls, config))
    result = model.calls[2][-1]
    assert isinstance(result, ToolMessage)
    assert json.loads(result.text)["sources"] == [
        {"url": "https://example.org/a", "title": "예시", "excerpt": "가" * 450, "date": ""}
    ]
    send.assert_awaited_once()
    request = send.await_args.args[0]
    assert request.method == "POST" and str(request.url) == "https://api.exa.ai/search"
    assert request.headers["x-api-key"] == "fixture-only"
    assert json.loads(request.content) == {
        "query": query,
        "type": "lite",
        "numResults": 5,
        "contents": {"highlights": True},
    }


def test_guard_and_parallel_limit(send):
    send.return_value = httpx.Response(200, json={"results": []})

    async def scenario():
        search = search_tool()
        for term in (" ", "https://example.org", "a" * 201, "010-0000-0000", "token=fixture"):
            assert "보내지 않았습니다" in await search.ainvoke({"query": term})
        send.assert_not_called()
        results = await asyncio.gather(*(search.ainvoke({"query": t}) for t in ("가", "나")))
        assert any("한도" in item for item in results)
        assert any('{"sources": []}' == item for item in results)
        send.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [200, 401, 429, 500, None])
def test_failure_has_no_raw_body_or_key(send, status):
    if status:
        send.return_value = httpx.Response(status, text="fixture-only")
    else:
        send.side_effect = httpx.ReadTimeout("fixture-only")
    call = {"type": "tool_call", "name": "web_search", "args": {"query": "서울 날씨"}, "id": "s"}
    result = asyncio.run(search_tool().ainvoke(call))
    assert result.status == "success" and result.artifact == "failed"
    assert "실패" in result.text and "fixture-only" not in str(result)
