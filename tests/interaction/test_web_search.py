import asyncio
import json
from threading import Event
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from app.integration.connectors import search as search_provider
from app.interaction import web_search
from app.interaction.web_search import SearchPreview, SearchSource, resolve_answer, search_tool
from app.playground import app
from app.runtime import runs
from tests.runtime.api_helpers import wait_for_run

from .computer_use.test_preview import Script, task, tool


@pytest.fixture
def send(monkeypatch):
    monkeypatch.delenv("WEB_SEARCH_PROVIDER", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setenv("EXA_API_KEY", "fixture-only")
    mock = AsyncMock()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock)
    return mock


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        yield client


@pytest.mark.parametrize("browser", [False, True])
def test_public_search_through_agent(client, send, monkeypatch, browser):
    query = "용인 미용실"
    model = Script(
        tool("web_search", query=f"  {query} "),
        AIMessage(content='{"message":"검색 완료","source_ids":[1],"preview_id":1}'),
        AIMessage(content="ok"),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(
        200,
        json={
            "results": [
                {"url": "https://example.org/a", "title": "예시", "highlights": ["가" * 1300]},
                {"url": "javascript:alert(1)"},
                {"url": "https://example.org/b?access_token=fixture-only"},
                {"url": "https://example.org/c", "title": "bearer fixture-only"},
            ],
            "metadata": "ignored",
        },
    )
    # 도구 등록만 확인하고 실제 브라우저 소켓은 열지 않는다.
    if browser:
        monkeypatch.setenv("HEARTS_BROWSER", "1")
    config = client.get("/config").json()
    names = (
        ["get_schedule", "web_search"]
        + (["browser_use"] if browser else [])
        + ["ask_user", "plan_task"]
    )
    assert [item["name"] for item in config["tools"]] == names
    run_id = client.post("/runs", json={"message": query + " 추천해줘"}).json()["run_id"]
    path = f"/runs/{run_id}"
    raw = client.get(path + "/events").text
    assert "fixture-only" not in raw and "가" * 10 not in raw
    blocks = raw.strip().split("\n\n")
    *events, result = [json.loads(b.split("data: ")[1]) for b in blocks]
    trace = [e for e in events if "event_type" in e]
    assert [e["sequence"] for e in trace] == list(range(1, len(trace) + 1))
    assert query not in str(trace)
    searches = [e for e in events if "search" in e]
    searching = {
        "query": query,
        "status": "searching",
        "sources": [],
        "acknowledgement": "찾아볼게요",
    }
    ready = {
        **searching,
        "status": "ready",
        "sources": [{"title": "예시", "url": "https://example.org/a"}],
    }
    assert searches == [
        {"run_id": run_id, "search": searching},
        {"run_id": run_id, "search": ready},
    ]
    pos = events.index(searches[0])
    assert events[pos - 1]["event_type"] == "tool_started"
    assert events[pos + 2]["event_type"] == "tool_completed"
    assert events[pos + 2]["tool_outcome"] == "succeeded"
    assert blocks[pos].startswith(f"id: {pos + 1}\nevent: search\n")
    replay = client.get(path + "/events", headers={"Last-Event-ID": str(pos + 1)})
    assert replay.text.startswith(f"id: {pos + 2}\nevent: search\n")
    assert "searching" not in replay.text
    assert result == client.get(path + "?after=0").json()
    assert result["search"] == ready and result["message"] == "검색 완료"
    assert result["sources"] == ready["sources"]
    assert result["preview_url"] == "https://example.org/a"
    assert "source_ids" not in str(model.calls[1])
    assert "2~6개 단어" in model.calls[1][1].text
    assert model.calls[2][0] == model.calls[1][0]
    assert model.calls[2][1].text.count(web_search.TEXT_ANSWER_RULES) == 1
    assert result["summary"]["model_calls"] == 2
    assert "찾아볼게요" not in str(model.calls)

    mock = client.post("/runs", json={"message": query + " 추천해줘", "mode": "mock"}).json()
    assert "event: search" not in client.get(f"/runs/{mock['run_id']}/events").text
    assert model.calls[0][0] == names
    assert model.calls[3][0] == ["get_schedule", "ask_user", "plan_task"]
    assert "fixture-only" not in str((model.calls, config))
    result = model.calls[2][-1]
    assert isinstance(result, ToolMessage)
    assert json.loads(result.text)["sources"] == [
        {"id": 1, "domain": "example.org", "title": "예시", "excerpt": "가" * 1200, "date": ""}
    ]
    send.assert_awaited_once()
    request = send.await_args.args[0]
    assert request.method == "POST" and str(request.url) == "https://api.exa.ai/search"
    assert request.headers["x-api-key"] == "fixture-only"
    assert json.loads(request.content) == {
        "query": query,
        "type": "auto",
        "numResults": 8,
        "contents": {"highlights": {"maxCharacters": 1200}},
    }


@pytest.mark.parametrize(
    "action", [None, tool("get_schedule", day="월요일"), tool("web_search", query="")]
)
def test_no_search_answer_rules_without_a_search_request(client, send, monkeypatch, action):
    model = Script(*([action] if action else []), AIMessage(content="평소 답변"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "안녕"}).json()
    path = "/runs/" + run["run_id"]
    assert "event: search" not in client.get(path + "/events").text
    result = client.get(path).json()
    assert result["message"] == "평소 답변"
    assert result["summary"]["model_calls"] == (2 if action else 1)
    assert "web_search" in model.calls[0][0]
    for messages in model.calls[1:]:
        for marker in ("source_ids", "preview_id", "질문에 바로 답하는", "마크다운", "발췌만으로"):
            assert marker not in str(messages)
    send.assert_not_called()


@pytest.mark.parametrize("code,status", [(200, "empty"), (503, "failed")])
def test_attempted_search_keeps_answer_rules_without_sources(
    client, send, monkeypatch, code, status
):
    model = Script(
        tool("web_search", query="달 얼음"),
        AIMessage(content='{"message":"확인하지 못했어요.","source_ids":[],"preview_id":null}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(code, json={"results": []})
    run = client.post("/runs", json={"message": "달 얼음 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    client.get(path + "/events")
    result = client.get(path).json()
    assert result["search"]["status"] == status
    assert result["message"] == "확인하지 못했어요." and result["sources"] == []
    assert result["summary"]["model_calls"] == 2
    assert "source_ids" not in str(model.calls[1])
    assert model.calls[2][1].text.count(web_search.TEXT_ANSWER_RULES) == 1
    send.assert_awaited_once()


def test_all_eight_results_reach_model_and_last_can_be_cited(client, send, monkeypatch):
    items = [
        {"title": str(i), "url": f"https://example.org/{i}", "highlights": ["가" * 900, "나" * 600]}
        for i in range(1, 9)
    ]
    send.return_value = httpx.Response(200, json={"results": items})
    model = Script(
        tool("web_search", query="달 얼음"),
        AIMessage(content='{"message":"극지방에 있어요.","source_ids":[8],"preview_id":8}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "달 얼음 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    client.get(path + "/events")
    result = client.get(path).json()
    sources = json.loads(model.calls[2][-1].text)["sources"]
    assert [s["id"] for s in sources] == list(range(1, 9))
    assert all(s["excerpt"] == "가" * 900 + " " + "나" * 299 for s in sources)
    assert result["preview_url"] == items[-1]["url"]
    assert result["sources"] == [{"title": "8", "url": items[-1]["url"]}]
    send.assert_awaited_once()


def test_selected_sources_are_resolved_once(client, send, monkeypatch):
    items = [{"title": f"자료 {i}", "url": f"https://example.org/{i}"} for i in range(1, 5)]
    send.return_value = httpx.Response(
        200, json={"results": [{"url": "javascript:void()"}, *items]}
    )
    model = Script(
        tool("web_search", query="달 극지방 얼음"),
        AIMessage(content='{"message":"극지방에 있어요.","source_ids":[2,4,2,0,7],"preview_id":4}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "달 어디에 얼음이 있는지 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    client.get(path + "/events")
    result = client.get(path).json()
    assert result["message"] == "극지방에 있어요."
    assert result["search"]["query"] == "달 극지방 얼음"
    assert result["search"]["sources"] == items
    assert result["sources"] == [items[1], items[3]]
    assert result["preview_url"] == items[3]["url"]
    assert result["summary"]["model_calls"] == 2
    send.assert_awaited_once()


def test_local_format_recovery_never_invents_sources():
    a = SearchSource(title="예시", url="https://example.org/a")
    b = SearchSource(title="자료", url="https://example.org/b")
    ready = SearchPreview(query="주제", status="ready", sources=[a, b])
    raw = '{"message":"[내용](https://other.org/x) https://other.org/y","source_ids":[2],"preview_id":1}'
    assert resolve_answer("\x60\x60\x60json\n" + raw + "\n\x60\x60\x60", ready) == (
        "내용",
        [b],
        b.url,
    )
    assert resolve_answer(raw, SearchPreview(query="주제", status="empty")) == ("내용", [], None)
    invalid = '{"message":"확인했어요.","source_ids":[true],"preview_id":1}'
    assert resolve_answer(invalid, ready) == ("확인했어요.", [], None)
    assert resolve_answer('{"message":', ready) == (
        "검색 결과에서 답변을 확인하지 못했어요.",
        [],
        None,
    )
    assert resolve_answer("결과입니다.\n" + raw, ready) == ("내용", [b], b.url)
    plain = "본문[1]\n출처: https://example.org/b\nhttps://example.org/b\nhttps://other.org/z"
    assert resolve_answer(plain, ready) == ("본문", [b], b.url)


def test_ordinary_answer_loses_only_bold_and_heading_marks():
    answer = "## 요약\n**서울**은 맑고 **부산**은 흐려요.\n- 2**3**2은 512\n#1 추천\n"
    code = "```python\n# 주석\nprint(**값**)\n```"
    assert web_search.without_marks(answer + code) == (
        "요약\n서울은 맑고 부산은 흐려요.\n- 2**3**2은 512\n#1 추천\n" + code
    )


def test_search_message_is_plain_text():
    text = (
        "## **달의 얼음**\n\n> - **극지방**에 있어요.\n"
        "1. [관측 자료](https://example.org/a) [1]\n"
        "2. \x60C++\x60, C#, ice_data_1, 3.14, 2 * 3, -5°C\n"
        "|장소|관측|\n|---|---|\n|달|얼음|"
    )
    raw = json.dumps({"message": text, "source_ids": [1], "preview_id": 1})
    source = SearchSource(title="예시", url="https://example.org/a")
    ready = SearchPreview(query="달", status="ready", sources=[source])
    message, sources, url = resolve_answer(raw, ready)
    assert message == (
        "달의 얼음\n\n극지방에 있어요.\n관측 자료\n"
        "C++, C#, ice_data_1, 3.14, 2 * 3, -5°C\n장소 · 관측\n달 · 얼음"
    )
    assert sources == [source] and url == source.url


@pytest.mark.parametrize(
    "setting,tavily_key,exa_key,expected",
    [
        ("", True, True, "tavily"),
        ("", True, False, "tavily"),
        ("", False, True, "exa"),
        ("", False, False, None),
        ("tavily", False, True, None),
        ("exa", True, False, None),
        ("invalid", True, True, None),
        (" EXA ", True, True, "exa"),
        ("tavily", True, True, "tavily"),
    ],
)
def test_server_selects_primary_and_does_not_retry_empty_results(
    client, send, monkeypatch, setting, tavily_key, exa_key, expected
):
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", setting)
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-t" if tavily_key else " ")
    monkeypatch.setenv("EXA_API_KEY", "fixture-e" if exa_key else " ")
    assert search_provider.provider() == expected
    config = client.get("/config").json()
    assert ("web_search" in [t["name"] for t in config["tools"]]) == bool(expected)
    send.return_value = httpx.Response(200, json={"results": []})
    results = asyncio.run(search_provider.search("moon ice"))
    if expected is None:
        assert results is None
        send.assert_not_called()
        return
    assert results == []
    send.assert_awaited_once()
    request = send.await_args.args[0]
    assert request.url.host == {"exa": "api.exa.ai", "tavily": "api.tavily.com"}[expected]
    assert "language" not in json.loads(request.content)
    if expected == "exa":
        assert (
            request.headers["x-api-key"] == "fixture-e" and "authorization" not in request.headers
        )
    else:
        assert (
            request.headers["authorization"] == "Bearer fixture-t"
            and "x-api-key" not in request.headers
        )


def test_tavily_default_through_agent(client, send, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    model = Script(
        tool("web_search", query="달 극지방 관측"),
        AIMessage(content='{"message":"얼음을 관측했어요.","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(
        200,
        json={
            "answer": "unused-answer",
            "results": [
                {
                    "url": "https://example.org/a",
                    "title": "달",
                    "content": "가" * 1500,
                    "published_date": "2026-01-02T00:00:00Z",
                },
                {"url": "javascript:alert(1)"},
                {"url": "https://example.org/b?tavilyApiKey=fixture"},
                {"url": "https://example.org/c", "content": "tvly-fixture"},
            ],
        },
    )
    run = client.post("/runs", json={"message": "달 극지방 관측 결과 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    events = client.get(path + "/events").text
    result = client.get(path).json()
    assert result["summary"]["model_calls"] == 2
    assert result["message"] == "얼음을 관측했어요."
    assert result["sources"] == [{"title": "달", "url": "https://example.org/a"}]
    assert result["preview_url"] == "https://example.org/a"
    assert result["search"]["acknowledgement"] == "찾아볼게요"
    assert "질문에 바로 답하는" not in str(model.calls[1])
    rules = model.calls[2][1].text
    assert "질문에 바로 답하는 짧고 자연스러운 한 문장" in rules
    assert "꼭 필요한 조건이나 이유가 있을 때만 한 문장을 더" in rules
    assert "1~3문장" not in rules
    assert "fixture" not in events and "가" * 10 not in events
    assert "unused-answer" not in str(model.calls) and "fixture" not in str(model.calls)
    assert json.loads(model.calls[2][-1].text)["sources"] == [
        {
            "id": 1,
            "domain": "example.org",
            "title": "달",
            "excerpt": "가" * 1200,
            "date": "2026-01-02",
        }
    ]
    send.assert_awaited_once()
    request = send.await_args.args[0]
    assert str(request.url) == "https://api.tavily.com/search"
    assert request.headers["authorization"] == "Bearer fixture-tavily"
    assert "x-api-key" not in request.headers
    assert json.loads(request.content) == {
        "query": "달 극지방 관측",
        "search_depth": "advanced",
        "max_results": 8,
        "chunks_per_source": 2,
        "include_published_date": True,
        "include_answer": False,
        "include_raw_content": False,
        "language": "ko",
    }


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("fixture-error"),
        TimeoutError(),
        httpx.Response(429, text="fixture-error"),
        httpx.Response(503, text="fixture-error"),
        httpx.Response(200, json={"results": [{"content": "missing URL"}]}),
    ],
)
def test_tavily_failure_uses_exa_within_same_search(client, send, monkeypatch, failure):
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    query = "달 극지방 관측"
    model = Script(
        tool("web_search", query=query),
        AIMessage(content='{"message":"얼음을 관측했어요.","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    item = {
        "url": "https://example.org/moon",
        "title": "달 관측",
        "highlights": ["극지방에서", "얼음을 관측했다."],
        "publishedDate": "2026-01-02T00:00:00Z",
    }
    send.side_effect = [failure, httpx.Response(200, json={"results": [item]})]
    run = client.post("/runs", json={"message": "달 극지방 관측 결과 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    events = client.get(path + "/events").text
    result = client.get(path).json()
    primary, backup = [call.args[0] for call in send.await_args_list]
    assert primary.url.host == "api.tavily.com" and backup.url.host == "api.exa.ai"
    assert json.loads(primary.content)["query"] == json.loads(backup.content)["query"] == query
    assert "authorization" not in backup.headers and backup.headers["x-api-key"] == "fixture-only"
    assert events.count("event: search") == 2 and result["search"]["status"] == "ready"
    assert "fixture" not in events and "fixture" not in str(model.calls)
    assert result["summary"]["model_calls"] == 2
    assert result["preview_url"] == item["url"]
    assert model.calls[2][1].text.count(web_search.TEXT_ANSWER_RULES) == 1
    assert json.loads(model.calls[2][-1].text) == {
        "sources": [
            {
                "title": "달 관측",
                "excerpt": "극지방에서 얼음을 관측했다.",
                "date": "2026-01-02",
                "id": 1,
                "domain": "example.org",
            }
        ]
    }


def test_guard_and_parallel_limit(send):
    send.return_value = httpx.Response(200, json={"results": []})

    async def scenario():
        updates = []
        search = search_tool(updates.append)
        for term in (
            " ",
            "https://example.org",
            "a" * 201,
            "010-0000-0000",
            "token=fixture",
            "tvly-fixture",
        ):
            assert "보내지 않았습니다" in await search.ainvoke({"query": term})
        assert not updates
        send.assert_not_called()
        results = await asyncio.gather(*(search.ainvoke({"query": t}) for t in ("가", "나")))
        assert any("한도" in item for item in results)
        assert [json.loads(item) for item in results if item.startswith("{")] == [{"sources": []}]
        send.assert_awaited_once()
        assert [u.status for u in updates] == ["searching", "empty"]
        assert updates[0].query == updates[1].query

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [200, 401, 429, 500, None])
@pytest.mark.parametrize(
    "provider,exa_key,hosts",
    [
        ("tavily", False, ["api.tavily.com"]),
        ("exa", True, ["api.exa.ai"]),
        ("tavily", True, ["api.tavily.com", "api.exa.ai"]),
    ],
)
def test_failure_has_no_raw_body_or_key(send, status, provider, exa_key, hosts, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-only")
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", provider)
    if not exa_key:
        monkeypatch.delenv("EXA_API_KEY")
    if status:
        send.return_value = httpx.Response(status, text="fixture-only")
    else:
        send.side_effect = httpx.ReadTimeout("fixture-only")
    updates = []
    call = {"type": "tool_call", "name": "web_search", "args": {"query": "서울 날씨"}, "id": "s"}
    result = asyncio.run(search_tool(updates.append).ainvoke(call))
    assert [attempt.args[0].url.host for attempt in send.await_args_list] == hosts
    assert result.status == "success" and result.artifact == "failed"
    assert "실패" in result.text and "fixture-only" not in str(result)
    assert [u.status for u in updates] == ["searching", "failed"]
    assert not updates[-1].sources and "fixture-only" not in str(updates)


def test_search_polling_before_results_and_cancel(client, send, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-tavily")
    started = Event()

    async def pause(request):
        started.set()
        await asyncio.Future()

    send.side_effect = pause
    model = Script(tool("web_search", query="서울 날씨"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "서울 날씨 알려줘"}).json()
    path = "/runs/" + run["run_id"]
    assert started.wait(2)
    assert client.get(path).json()["search"] == {
        "status": "searching",
        "query": "서울 날씨",
        "sources": [],
        "acknowledgement": "찾아볼게요",
    }
    stopped = client.post(path + "/cancel").json()
    assert stopped["status"] == "cancelled" and stopped["search"] is None
    events = client.get(path + "/events").text
    assert events.count("event: search") == 1 and "tool_cancelled" in events
    send.assert_awaited_once()


def test_voice_search_has_no_text_acknowledgement(client, send, monkeypatch):
    class VoiceScript(Script):
        async def astream(self, messages, *, max_tokens):
            assert "출처 URL만" in messages[1].text
            assert "질문에 바로 답하는" not in messages[1].text
            assert "source_ids" not in str(messages)
            yield AIMessageChunk(content="검색을 마쳤어요.")

    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    model = VoiceScript(tool("web_search", query="서울 날씨"), AIMessage(content="완료"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(200, json={"results": [{"url": "https://example.org"}]})
    run = client.post("/runs", json={"message": "서울 날씨 알려줘", "voice": True}).json()
    path = "/runs/" + run["run_id"]
    raw = client.get(path + "/events").text
    assert raw.count("event: search") == 2 and "찾아볼게요" not in raw
    assert "event: sentence" in raw
    result = client.get(path).json()
    assert result["message"] == "검색을 마쳤어요."
    assert result["search"]["acknowledgement"] is None
    assert result.get("sources") is None and result.get("preview_url") is None
    assert "source_ids" not in str(model.calls)
    assert "출처 URL만" not in str(model.calls[1])
    send.assert_awaited_once()


def _answer(client, path):
    waiting = wait_for_run(client, path, "waiting_clarification")
    client.post(
        path + "/answer",
        json={"question_id": waiting["clarification"]["question_id"], "text": "공개 관측 자료"},
    ).raise_for_status()
    return waiting["search"]


@pytest.mark.parametrize("status", ["ready", "empty", "failed"])
def test_question_cannot_replace_numbered_search_sources(client, send, monkeypatch, status):
    first = [{"title": "첫 자료", "url": "https://example.org/first"}] if status == "ready" else []
    send.side_effect = [
        httpx.Response(503 if status == "failed" else 200, json={"results": first}),
        httpx.Response(200, json={"results": [{"url": "https://example.org/second"}]}),
    ]
    model = Script(
        tool("web_search", query="달 얼음"),
        tool("ask_user", question="어떤 자료를 정리할까요?", options=[]),
        tool("web_search", query="달 표면"),
        AIMessage(content='{"message":"처음 조회한 결과입니다.","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "달 얼음 자료 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    original = _answer(client, path)
    assert original["status"] == status
    result = wait_for_run(client, path, "completed")
    assert result["search"] == original
    assert result["sources"] == first
    assert result["preview_url"] == (first[0]["url"] if first else None)
    assert client.get(path + "/events").text.count("event: search") == 2
    send.assert_awaited_once()


def test_first_valid_search_can_follow_a_question(client, send, monkeypatch):
    send.return_value = httpx.Response(200, json={"results": [{"url": "https://example.org/a"}]})
    model = Script(
        tool("web_search", query=""),
        tool("ask_user", question="어떤 자료를 찾을까요?", options=[]),
        tool("web_search", query="달 관측"),
        AIMessage(content='{"message":"확인했습니다.","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "달 자료 찾아줘"}).json()
    path = "/runs/" + run["run_id"]
    assert _answer(client, path) is None
    assert wait_for_run(client, path, "completed")["preview_url"] == "https://example.org/a"
    send.assert_awaited_once()
    assert json.loads(send.await_args.args[0].content)["query"] == "달 관측"


def test_restore_unfinished_search_continues_the_same_query(send, monkeypatch):
    model = Script(
        tool("web_search", query="달 관측"),
        AIMessage(content='{"message":"조회 완료","source_ids":[1],"preview_id":1}'),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def scenario():
        started = asyncio.Event()

        async def fetch(request):
            if not started.is_set():
                started.set()
                await asyncio.Future()
            return httpx.Response(200, json={"results": [{"url": "https://example.org/a"}]})

        send.side_effect = fetch
        run = runs.Run("달 관측 자료", "bedrock", task().scope)
        await asyncio.wait_for(started.wait(), timeout=3)
        assert run.view().search.status == "searching"
        await run.suspend()
        restored = (await runs.restore_runs(run.storage, None))[run.id]
        await restored.worker
        assert restored.view().preview_url == "https://example.org/a"
        queries = [json.loads(m.args[0].content)["query"] for m in send.await_args_list]
        assert queries == ["달 관측", "달 관측"]

    asyncio.run(scenario())


@pytest.mark.parametrize("abrupt", [False, True])
@pytest.mark.parametrize("repeat", [False, True])
def test_restore_search_while_generating_answer(send, monkeypatch, abrupt, repeat):
    model = Script(
        tool("web_search", query="서울 날씨"),
        "block",
        *([tool("web_search", query="강수 예보")] if repeat else []),
        AIMessage(content="완료"),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    send.return_value = httpx.Response(200, json={"results": [{"url": "https://example.org/a"}]})

    async def scenario():
        run = runs.Run("서울 날씨 알려줘", "bedrock", task().scope)
        async with asyncio.timeout(3):
            while len(model.calls) < 3:
                await asyncio.sleep(0.01)
        preview = run.view().search
        assert preview.status == "ready" and preview.sources[0].title == ""
        assert preview.acknowledgement == "찾아볼게요"
        if abrupt:
            run.suspending = True
            await run._stop()
        else:
            await run.suspend()
        restored = (await runs.restore_runs(run.storage, None))[run.id]
        await restored.worker
        assert restored.view().message == "완료" and restored.view().search == preview
        assert model.calls[-1][1].text.count(web_search.TEXT_ANSWER_RULES) == 1
        assert sum(e.startswith("event: search") for e in restored.events) == 2
        send.assert_awaited_once()

    asyncio.run(scenario())


def test_browser_fallback_without_exa(client, send, monkeypatch):
    monkeypatch.delenv("EXA_API_KEY")
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    model = Script(AIMessage(content="안녕하세요"))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run = client.post("/runs", json={"message": "안녕"}).json()
    path = "/runs/" + run["run_id"]
    assert "event: search" not in client.get(path + "/events").text
    assert client.get(path).json()["search"] is None
    assert model.calls[0][0] == ["get_schedule", "browser_use", "ask_user", "plan_task"]
    send.assert_not_called()
