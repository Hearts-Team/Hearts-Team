"""Offline contract and isolation tests. The Chromium smoke runs separately."""

import asyncio
import hashlib
import json
import socket
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import httpx2
import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app.contracts import Scope, Task
from app.core import llm
from app.interaction.computer_use import agent, api, transport
from tests.runtime.openai_helpers import call, message, response
from tests.runtime.test_bedrock import aws_client as aws_client


class Script:
    """A per-request LangChain-compatible stand-in, never wired into the deployment."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def bind_tools(self, tools, **options):
        self.calls.append(([getattr(t, "name", t) for t in tools], options))
        return self

    async def ainvoke(self, messages):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if reply == "block":
            await asyncio.Event().wait()
        return reply


def tool(name, **args):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": str(uuid4())}],
        response_metadata={"stopReason": "tool_use"},
    )


def task():
    return Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal="https://example.com 링크 확인",
    )


@pytest.mark.parametrize(
    "bad",
    [
        "http://example.com",
        "https://169.254.169.254/",
        "file:///tmp/path",
        "https://localhost",
        "https://example.com:8443",
        "https://user:pass@example.com",
        "https://[::1]",
        "https://example.com:invalid",
        "https://example.com\\@other.com",
        "https://127.1",
    ],
)
def test_reject_non_public_urls(bad):
    assert not transport.https(bad)
    with pytest.raises(ValueError):
        agent.initial_action(bad, "열어 줘")


@pytest.mark.parametrize("record", ["127.0.0.1", "169.254.169.254", "172.31.0.3", "224.0.0.1"])
def test_dns_uses_only_public_answers(monkeypatch, record):
    monkeypatch.setattr(socket, "gethostbyname_ex", lambda name: (name, [], ["8.8.8.8", record]))
    with pytest.raises(ValueError):
        asyncio.run(transport.public_address("test.invalid"))


@pytest.mark.parametrize(
    "finish_step, reason",
    [
        (tool("NextStep", action="done"), None),
        (tool("NextStep", action="done", index=-1), "invalid_action"),
        (tool("NextStep", action="follow", index=20), "invalid_action"),
        (AIMessage(content="no further action"), "invalid_action"),
    ],
)
def test_inner_actions_and_images_stay_inside_browser_budget(finish_step, reason):
    async def scenario(directory):
        actions, frames = [], []

        async def worker(reader, writer):
            for title in ("첫 페이지", "다음 페이지"):
                actions.append(json.loads(await reader.readline()))
                page = dict(
                    title=title,
                    text="test",
                    links=["다음"],
                    url="https://example.com",
                    jpeg="test-image",
                )
                writer.write(json.dumps(page).encode() + b"\n")
                await writer.drain()
            writer.close()

        model = Script(
            tool("browser_use", target="https://example.com"), AIMessage(content="읽었습니다.")
        )
        inner = Script(tool("NextStep", action="follow", index=0), finish_step)
        async with await asyncio.start_unix_server(worker, directory / "worker.sock"):
            result = await agent.run(
                model,
                task(),
                lambda *args: frames.append(args),
                directory,
                browser_factory=lambda: inner,
            )
        assert result.status == "completed"
        assert actions == [
            {"action": "open", "url": "https://example.com"},
            {"action": "follow", "index": 0},
        ]
        assert len([item for item in frames if item[1]]) == 2
        assert model.calls[0][0] == ["browser_use"]
        assert len(model.calls) == 3 and len(inner.calls) == 4
        last = model.calls[-1][-1]
        assert isinstance(last, ToolMessage)
        evidence = json.loads(last.text)
        assert evidence["status"] == ("partial" if reason else "observed")
        assert evidence.get("reason") == reason
        assert "다음 페이지" in last.text
        assert "test-image" not in str(model.calls)
        assert "test-image" not in str(inner.calls)

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        asyncio.run(scenario(Path(tmp)))


def auth(owner="one"):
    return {"Authorization": f"Bearer {owner}"}


@contextmanager
def client(model, **kwargs):
    allowed = {hashlib.sha256(o.encode()).hexdigest() for o in ("one", "two")}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        app = api.create_api(
            model, allowed, kwargs.pop("expires", time.time() + 600), Path(tmp), **kwargs
        )
        with TestClient(app) as conn:
            yield conn


def finish(conn, path):
    for _ in range(150):
        data = conn.get(path, headers=auth()).json()
        if data["status"] != "running":
            return data
        time.sleep(0.01)
    pytest.fail("task did not finish")


def test_normal_chat_owner_auth_and_idempotency():
    model = Script(AIMessage(content="5"))
    with client(model) as c:
        body = {"id": str(uuid4()), "message": "2+3"}
        path = "/preview/tasks/" + body["id"]
        assert c.get("/preview/me").status_code == 401
        assert c.post("/preview/tasks", headers=auth("unknown"), json=body).status_code == 401
        assert (
            c.get("/preview/me", headers=auth()).json()
            != c.get("/preview/me", headers=auth("two")).json()
        )
        assert (
            c.post("/preview/tasks", headers=auth(), json={**body, "owner": "one"}).status_code
            == 422
        )
        assert c.post("/preview/tasks", headers=auth(), json=body).status_code == 202
        data = finish(c, path)
        assert data["reply"] == "5" and data["frame"] == 0 and data["jpeg"] is None
        assert c.get(path, headers=auth()).headers["cache-control"] == "private, no-store"
        assert c.post("/preview/tasks", headers=auth(), json=body).json() == data
        assert (
            c.post("/preview/tasks", headers=auth(), json={**body, "message": "new"}).status_code
            == 409
        )
        assert c.get(path, headers=auth("two")).status_code == 404
        assert c.delete(path, headers=auth("two")).status_code == 404
        assert len(model.calls) == 2


def test_cancel_timeout_and_expiry():
    with client(Script("block")) as c:
        key = str(uuid4())
        data = {"id": key, "message": "기다려"}
        assert c.post("/preview/tasks", headers=auth(), json=data).status_code == 202
        assert (
            c.post("/preview/tasks", headers=auth(), json={**data, "id": str(uuid4())}).status_code
            == 429
        )
        assert c.delete("/preview/tasks/" + key, headers=auth()).json()["status"] == "cancelled"
        assert finish(c, "/preview/tasks/" + key)["status"] == "cancelled"
    with client(Script("block"), timeout=0.03) as c:
        c.post("/preview/tasks", headers=auth(), json=data)
        assert finish(c, "/preview/tasks/" + key)["status"] == "failed"
    with client(Script(), expires=time.time() - 1) as c:
        assert c.get("/preview/me", headers=auth()).status_code == 401


def test_new_frame_only_and_clean_cancel():
    job = api.Job(uuid4(), uuid4(), "hash")
    job.report("열기", "jpeg", "https://example.com")
    assert job.view()["jpeg"] == "jpeg"
    assert job.view(after=1)["jpeg"] is None
    job.cancel()
    job.report("late update", "other", "https://example.com")
    assert job.view()["jpeg"] is None and job.view()["url"] is None


def test_only_the_approved_search_endpoint_can_be_generated():
    expected = {"action": "search", "query": "테스트 예시"}
    assert agent.initial_action("테스트 예시", "찾아줘") == expected
    assert (
        agent.initial_action(
            "https://search.naver.com/search.naver?query=%ED%85%8C%EC%8A%A4%ED%8A%B8+예시&url=other",
            "찾아줘",
        )
        == expected
    )
    with pytest.raises(ValueError):
        agent.initial_action("https://search.naver.com/search.naver?query=a&query=b", "찾아줘")


@pytest.mark.parametrize(
    "target, question, opened",
    [
        ("https://example.com/change?confirm=1", "찾아줘", "https://example.com/"),
        ("https://example.com/?q=memo", "찾아줘", "https://example.com/"),
        ("https://EXAMPLE.com:443/a#b", "찾아줘", "https://example.com/"),
        ("https://example.com/a", "https://example.com/a 열어줘", "https://example.com/a"),
        ("https://example.com/a/b", "https://example.com/a 열어줘", "https://example.com/"),
    ],
)
def test_an_address_the_user_did_not_give_opens_only_the_site_home(target, question, opened):
    assert agent.initial_action(target, question) == {"action": "open", "url": opened}


def test_named_navigation_requires_one_unambiguous_label():
    question = "페이지에 들어가 Get started 링크를 연 뒤 제목을 알려줘"
    assert agent.named_link(question, ["Python", "Get started"]) == 1
    assert agent.named_link(question, ["Get started", "Get started"]) is None
    assert agent.named_link("구매하기 버튼을 눌러줘", ["구매하기"]) is None
    assert agent.named_link("Get started 링크를 열지 말고 요약해줘", ["Get started"]) is None


@pytest.fixture
def browser_budget(tmp_path, monkeypatch):
    path = tmp_path / "browser.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    return path


@pytest.fixture
def browser_http(browser_budget, monkeypatch):
    """Exercise the SDK and the real per-run ledger, replacing only HTTP."""
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    sent, replies = [], []

    async def send(transport, request):
        sent.append(json.loads(request.content))
        reply = replies.pop(0)
        if reply == "timeout":
            raise httpx2.ReadTimeout("offline", request=request)
        return httpx2.Response(**reply)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send)
    model = llm.create_openai_model(api_key="offline-test")
    try:
        yield model, sent, replies, browser_budget
    finally:
        asyncio.run(model.root_async_client.close())


def assert_browser_cost(path, completed, *, pending):
    with closing(sqlite3.connect(path)) as db:
        holds = db.execute("SELECT amount, pending FROM open_reservations").fetchall()
        ((total,),) = db.execute("SELECT amount FROM spend WHERE bucket LIKE 'run:%'")
    if pending:
        ((amount, status),) = holds
        assert status == 1 and amount > 0
    else:
        assert not holds
        amount = 0
    # Each successful Responses fixture reports 12 input and 4 output tokens.
    assert total == completed * 32_000 + amount


@pytest.mark.parametrize(
    "code",
    [
        "ThrottlingException",
        "ServiceUnavailableException",
        "ValidationException",
        "AccessDeniedException",
    ],
)
def test_preview_bedrock_rejection_stops_the_outer_call(aws_client, browser_budget, run_logs, code):
    converse = aws_client.return_value.converse
    converse.side_effect = ClientError({"Error": {"Code": code}}, "Converse")
    frames = []
    result = asyncio.run(agent.run(llm.create_bedrock_model(), task(), lambda *a: frames.append(a)))
    assert result.status == "failed" and not frames
    assert converse.call_count == 1
    (attempt,) = [event for event in run_logs() if event["stage"] == "llm"]
    assert (attempt["role"], attempt["attempt"]) == ("agent", 1)
    assert not {"input_tokens", "output_tokens", "cost_nano_usd"} & attempt.keys()
    assert_browser_cost(browser_budget, 0, pending=True)


@pytest.mark.parametrize("failure", [None, "plan", "answer"])
def test_preview_charges_each_outer_and_browser_decision_once(browser_http, run_logs, failure):
    model, sent, replies, path = browser_http
    url = "https://example.com"
    unavailable = {"status_code": 503, "json": {"error": {"message": "offline"}}}
    replies.extend(
        [
            response(call("browser_use", target=url)),
            unavailable if failure == "plan" else response(call("NextStep", action="done")),
            unavailable if failure == "answer" else response(message("확인한 내용")),
        ]
    )
    actions = []

    async def worker(reader, writer):
        page = dict(title="문서", text="확인한 내용", links=["다음"], url=url, jpeg="", revision=1)
        while line := await reader.readline():
            actions.append(json.loads(line))
            writer.write(json.dumps(page).encode() + b"\n")
            await writer.drain()
        writer.close()

    async def scenario(directory):
        async with await asyncio.start_unix_server(worker, directory / "worker.sock"):
            return await agent.run(
                model, task(), lambda *_: None, directory, browser_factory=lambda: model
            )

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        result = asyncio.run(scenario(Path(tmp)))
    assert result.status == ("failed" if failure == "answer" else "completed")
    assert actions == [{"action": "open", "url": url}]
    opening, plan, answer = sent
    assert [body["tools"][0]["name"] for body in sent] == ["browser_use", "NextStep", "browser_use"]
    assert opening["input"] != answer["input"] and plan["tool_choice"]["name"] == "NextStep"
    (output,) = [item for item in answer["input"] if item["type"] == "function_call_output"]
    evidence = json.loads(output["output"])
    assert evidence["pages"][0]["text"] == "확인한 내용"
    if failure == "plan":
        assert evidence["status"] == "partial" and evidence["reason"] == "model_busy"
    else:
        assert evidence["status"] == "observed"

    attempts = [event for event in run_logs() if event["stage"] == "llm"]
    assert [event["role"] for event in attempts] == ["agent", "browser_plan", "agent"]
    assert len({event["call_id"] for event in attempts}) == 3
    for stage, event in zip(("opening", "plan", "answer"), attempts, strict=True):
        assert event["attempt"] == 1
        if stage == failure:
            assert event["status"] == "failed" and event["error_code"] == "MODEL_UNAVAILABLE"
            assert not {"input_tokens", "output_tokens", "cost_nano_usd"} & event.keys()
        else:
            assert (event["input_tokens"], event["output_tokens"], event["cost_nano_usd"]) == (
                12,
                4,
                32_000,
            )
    assert_browser_cost(path, 2 if failure else 3, pending=bool(failure))
