"""실제 OpenAI SDK가 생성하는 HTTP 요청을 네트워크 직전에서 확인한다."""

import asyncio
import json
import os
import sqlite3
import time
from functools import partial
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import llm
from app.memory.retrieval import Selection
from app.playground import app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("HEARTS_MAIN_MODEL", raising=False)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as client:
        yield client


@pytest.fixture
def api(monkeypatch):
    sent, responses = [], []

    async def send(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["Authorization"] == "Bearer offline-test"
        sent.append(json.loads(request.content))
        return httpx.Response(request=request, **responses.pop(0))

    transport = httpx.MockTransport(send)
    local = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(llm, "_LimitedOpenAI", partial(llm._LimitedOpenAI, http_async_client=local))
    yield sent, responses
    asyncio.run(local.aclose())


def response(*output, **kwargs):
    return {
        "status_code": 200,
        "json": {
            "id": f"resp_{uuid4().hex}",
            "object": "response",
            "created_at": 1,
            "model": "gpt-6.1-terra",
            "status": "completed",
            "output": list(output),
            "usage": {
                "input_tokens": 12,
                "output_tokens": 4,
                "total_tokens": 16,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
            **kwargs,
        },
    }


def call(name, **args):
    return {
        "type": "function_call",
        "name": name,
        "arguments": json.dumps(args),
        "call_id": "call_1",
        "id": "fc_1",
        "status": "completed",
    }


def message(text):
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def run(client):
    start = client.post("/runs", json={"message": "화요일 일정"})
    assert start.status_code == 202
    stream = client.get(f"/runs/{start.json()['run_id']}/events")
    assert "offline-test" not in stream.text
    return json.loads(stream.text.split("event: result\ndata: ")[-1])


def test_clarification_round_trip_carries_text_as_tool_output(client, api):
    sent, responses = api
    responses.extend(
        [
            response(call("ask_user", question="어느 요일인가요?", options=[])),
            response(message("확인했습니다.")),
        ]
    )
    start = client.post("/runs", json={"message": "일정을 확인해 줘"}).json()
    path = "/runs/" + start["run_id"]
    until = time.monotonic() + 3
    while time.monotonic() < until:
        view = client.get(path).json()
        if view["status"] != "running":
            break
        time.sleep(0.01)
    assert view["status"] == "waiting_clarification"
    assert "ask_user" in {t["name"] for t in sent[0]["tools"]}
    qid = view["clarification"]["question_id"]
    for invalid in ({"text": "  "}, {"text": "가" * 501}, {"option_id": "opt_1"}):
        assert (
            client.post(path + "/answer", json={"question_id": qid, **invalid}).status_code == 422
        )
    answer = {"question_id": qid, "text": "  화요일  "}
    assert client.post(path + "/answer", json=answer).status_code == 200
    stream = client.get(path + "/events").text
    assert "화요일" not in stream and "확인했습니다." in stream
    (output,) = [item for item in sent[1]["input"] if item["type"] == "function_call_output"]
    assert output["call_id"] == "call_1" and json.loads(output["output"]) == {"answer": "화요일"}


def test_default_requires_server_key_no_bedrock_fallback(client, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "  ")
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    assert client.get("/config").json()["openai_model"] is None
    result = run(client)
    assert result["status"] == "failed"
    assert "OPENAI_API_KEY" in result["message"]


def test_local_key_is_used_without_being_shown_and_keeps_bedrock(client, monkeypatch):
    key, sent = "sk-proj-" + "synthetic_" * 3, []

    async def send(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(request=request, **response(message("확인했어요")))

    local = httpx.AsyncClient(transport=httpx.MockTransport(send))
    monkeypatch.setattr(llm, "_LimitedOpenAI", partial(llm._LimitedOpenAI, http_async_client=local))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")

    assert client.put("/openai-key", json={"key": f" {key}\n"}).status_code == 204
    info = client.get("/config")
    assert key not in info.text
    assert info.json()["openai_model"] == "gpt-6.1-terra"
    assert info.json()["bedrock_model"] == "global.amazon.ergo-1.0"

    start = client.post("/runs", json={"message": "안녕", "mode": "openai"})
    stream = client.get(f"/runs/{start.json()['run_id']}/events")
    assert "확인했어요" in stream.text and key not in stream.text
    assert set(sent) == {f"Bearer {key}"}

    assert client.delete("/openai-key").status_code == 204
    assert client.get("/config").json()["openai_model"] is None
    asyncio.run(local.aclose())


@pytest.mark.parametrize("key", ["", "wrong-synthetic-key", "sk-synthetic\nX-Header: value"])
def test_malformed_local_key_is_not_stored_or_echoed(client, key):
    denied = client.put("/openai-key", json={"key": key})
    assert denied.status_code == 422
    assert "synthetic" not in denied.text
    assert os.environ["OPENAI_API_KEY"] == "offline-test"


def test_other_site_cannot_change_local_key(client):
    origin = {"Origin": "https://example.org"}
    body = {"key": "sk-synthetic-other-site"}
    assert client.put("/openai-key", json=body, headers=origin).status_code == 403
    assert client.delete("/openai-key", headers=origin).status_code == 403
    assert os.environ["OPENAI_API_KEY"] == "offline-test"


def test_default_terra_round_trip_with_tool_and_usage(client, api):
    sent, responses = api
    info = client.get("/config")
    assert "offline-test" not in info.text
    assert info.json()["default_mode"] == "openai"
    assert info.json()["openai_model"] == "gpt-6.1-terra"
    assert info.json()["bedrock_model"] is None
    responses.extend(
        [
            response(
                {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
                call("get_schedule", day="화요일"),
            ),
            response(message("오전 10시 팀 회의")),
        ]
    )
    result = run(client)
    assert result["mode"] == "openai" and result["status"] == "completed"
    assert result["message"] == "오전 10시 팀 회의"
    first, second = sent
    for body in sent:
        assert body["model"] == "gpt-6.1-terra" and body["store"] is False
        assert "previous_response_id" not in body
        assert "reasoning.encrypted_content" in body["include"]
        assert body["max_output_tokens"] == 1024
    assert "get_schedule" in {t["name"] for t in first["tools"]}
    assert any(item.get("encrypted_content") == "opaque" for item in second["input"])
    outputs = [item for item in second["input"] if item.get("type") == "function_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "call_1"
    assert "오전 10시 팀 회의" in outputs[0]["output"]
    usage = result["summary"]["bedrock"]
    assert (usage["total_requests"], usage["input_tokens"], usage["output_tokens"]) == (2, 24, 8)
    assert usage["models"][0]["model_id"] == "gpt-6.1-terra"
    assert usage["estimated_cost_usd"] == pytest.approx(0.000064)


@pytest.mark.parametrize(
    ("status", "code", "failure"),
    [
        (429, "rate_limit_exceeded", "RETRY_EXHAUSTED"),
        (429, "insufficient_quota", "OPENAI_QUOTA"),
        (429, "billing_hard_limit_reached", "OPENAI_QUOTA"),
        (503, "service_unavailable", "MODEL_UNAVAILABLE"),
        (401, "invalid_api_key", "OPENAI_ACCESS"),
        (404, "model_not_found", "OPENAI_ACCESS"),
    ],
)
def test_no_hanging_or_leaking_on_rejection(client, api, status, code, failure, run_logs):
    sent, responses = api
    responses.append(
        {
            "status_code": status,
            "headers": {"retry-after": "120"},
            "json": {"error": {"code": code, "message": "offline-test", "type": code}},
        }
    )
    result = run(client)
    assert result["status"] == "failed" and result["summary"]["failure_code"] == failure
    assert len(sent) == 1
    events = run_logs()
    assert "offline-test" not in json.dumps(events)
    (attempt,) = [e for e in events if e["stage"] == "llm"]
    if code == "rate_limit_exceeded":
        assert (attempt["status"], attempt["error_code"]) == ("throttled", "OPENAI_THROTTLED")
    else:
        assert (attempt["status"], attempt["error_code"]) == ("failed", failure)


def test_transient_limit_retries_only_the_model_step(client, api, monkeypatch, tmp_path):
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.setattr("app.runtime.runs.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.throttling.random.random", lambda: 0.0)
    sent, responses = api
    responses.extend(
        [
            response(call("get_schedule", day="화요일")),
            {
                "status_code": 429,
                "json": {"error": {"code": "rate_limit_exceeded", "message": "busy"}},
            },
            response(message("회의")),
        ]
    )
    result = run(client)
    assert result["status"] == "completed" and len(result["lookups"]) == 1
    usage = result["summary"]["bedrock"]
    assert usage["total_requests"] == len(sent) == 3
    assert usage["retries"] == 1 and usage["agent_calls"] == 2
    assert sent[1]["input"] == sent[2]["input"]
    assert usage["roles"][0]["retries"] == 1
    with sqlite3.connect(path) as db:
        assert (
            dict(db.execute("SELECT bucket, amount FROM spend"))["run:" + result["run_id"]] == 64000
        )


def test_openai_outage_after_tool_retries_only_the_answer(client, api, monkeypatch, run_logs):
    monkeypatch.setattr("app.runtime.runs.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.throttling.random.random", lambda: 0.0)
    sent, responses = api
    responses.extend(
        [
            response(call("get_schedule", day="화요일")),
            {"status_code": 503, "json": {"error": {"message": "offline-test"}}},
            response(message("회의")),
        ]
    )
    result = run(client)
    assert result["status"] == "completed" and len(result["lookups"]) == 1
    assert len(sent) == 3 and sent[1]["input"] == sent[2]["input"]
    attempts = [e for e in run_logs() if e["stage"] == "llm"]
    assert [(e["attempt"], e["status"], e.get("error_code")) for e in attempts] == [
        (1, "completed", None),
        (1, "failed", "MODEL_UNAVAILABLE"),
        (2, "completed", None),
    ]
    usage = result["summary"]["bedrock"]
    assert usage["retries"] == 1 and usage["agent_calls"] == 2
    assert usage["estimated_cost_usd"] is None  # 503은 과금 여부를 모른다.


def test_openai_mail_retry_uses_same_role_and_respects_server_delay(client, api, monkeypatch):
    from unittest.mock import AsyncMock

    from app.proactivity.detection import Meaning, ask, track_usage

    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"mail_classify":"luna"}')
    sent, responses = api
    responses.extend(
        [
            {
                "status_code": 503,
                "headers": {"retry-after-ms": "2500"},
                "json": {"error": {"message": "offline-test"}},
            },
            response(
                call("Meaning", steering=False, needed=True, what="일정", clues="", deadline=None)
            ),
        ]
    )
    wait = AsyncMock()
    with track_usage() as usage:
        answer = asyncio.run(ask(None, Meaning, [("human", "일정")], wait))
    assert answer.what == "일정"
    wait.assert_awaited_once_with(2.5)
    assert [r["model"] for r in sent] == ["gpt-6-luna"] * 2
    assert usage.summary().roles[0].role == "mail_classify"
    assert usage.summary().retries == 1


def test_truncated_tool_is_never_executed(client, api):
    sent, responses = api
    responses.append(
        response(
            call("get_schedule", day="화요일"),
            status="incomplete",
            incomplete_details={"reason": "max_output_tokens"},
        )
    )
    result = run(client)
    assert result["status"] == "failed" and result["lookups"] == []
    assert len(sent) == 1


def test_structured_memory_uses_terra(client, api):
    sent, responses = api
    responses.append(response(call("Selection", ids=[2])))
    chain = llm.create_openai_model().with_structured_output(Selection)
    assert asyncio.run(chain.ainvoke("선택", max_tokens=2048)).ids == [2]
    assert sent[0]["max_output_tokens"] == 2048


def test_openai_resumes_after_approval_without_repeating_tool(client, api, monkeypatch, tmp_path):
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_select":"luna"}')
    from app.contracts import ApprovalStatus, Scope
    from app.runtime import checkpoint, runs

    from .test_approval import Bank

    sent, responses = api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    first, second = response(call("pay", amount=3)), response(message("완료"))
    first["json"]["usage"]["input_tokens_details"]["cache_write_tokens"] = 4
    second["json"]["usage"]["input_tokens_details"]["cached_tokens"] = 8
    responses.extend([first, second])

    async def scenario():
        storage = checkpoint.memory_storage()
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        pending = runs.Run("test", "openai", scope, storage=storage)
        await pending.worker
        assert pending.waiting and not bank.sent
        await pending.suspend()
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
        monkeypatch.delenv("HEARTS_LLM_MODELS")
        restored = (await runs.restore_runs(storage, None))[pending.id]
        assert restored.mode == "openai"
        assert restored.routes.overrides == {"memory_select": "luna"}
        assert restored.decide(ApprovalStatus.APPROVED)
        await restored.worker
        assert restored.view().message == "완료" and len(bank.sent) == 1
        usage = restored.view().summary.bedrock
        assert usage.total_requests == len(sent) == 2
        assert usage.roles[0].requests == 2
        assert (usage.cache_read_tokens, usage.cache_write_tokens) == (8, 4)
        assert usage.cache_savings_usd == 0.0000066
        assert usage.estimated_cost_usd == 0.0000574
        assert [r["model"] for r in sent] == ["gpt-6.1-terra"] * 2
        with sqlite3.connect(path) as db:
            assert (
                dict(db.execute("SELECT bucket, amount FROM spend"))[f"run:{pending.id}"] == 57400
            )

    asyncio.run(scenario())


def test_terra_voice_answer_stream(client, api):
    from app.core.usage import UsageTracker, using

    sent, responses = api
    text = "일정을 확인했어요."
    completed = response(message(text))["json"]
    completed["usage"]["input_tokens_details"].update(cached_tokens=8, cache_write_tokens=2)
    events = [
        {"type": "response.created", "response": dict(completed, status="in_progress", output=[])},
        {
            "type": "response.output_text.delta",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
            "logprobs": [],
        },
        {"type": "response.completed", "response": completed},
    ]
    responses.append(
        {
            "status_code": 200,
            "headers": {"content-type": "text/event-stream"},
            "text": "".join(
                f"event: {event['type']}\ndata: {json.dumps(dict(event, sequence_number=i))}\n\n"
                for i, event in enumerate(events)
            ),
        }
    )

    async def scenario():
        model = llm.create_openai_model()
        tracker = UsageTracker()
        with using(tracker):
            chunks = [chunk async for chunk in model.astream("테스트", max_tokens=4096)]
        assert "".join(chunk.text for chunk in chunks) == text
        assert chunks[-1].usage_metadata["output_tokens"] == 4
        summary = tracker.summary()
        assert (summary.total_requests, summary.cache_read_tokens, summary.cache_write_tokens) == (
            1,
            8,
            2,
        )
        assert summary.estimated_cost_usd == 0.0000249

    asyncio.run(scenario())
    assert sent[0]["stream"] is True and sent[0]["max_output_tokens"] == 4096


def test_memory_is_billed_to_same_run_before_main_model(client, api, monkeypatch, tmp_path):
    sent, responses = api
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_extract":"luna"}')
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    memory = response(call("Extraction", remember=[], forget=[], asked=False), model="gpt-6-luna")
    memory["json"]["usage"]["input_tokens_details"]["cache_write_tokens"] = 8
    responses.extend([memory, response(message("완료"))])
    result = run(client)
    assert result["status"] == "completed"
    assert [r["model"] for r in sent] == ["gpt-6-luna", "gpt-6.1-terra"]
    usage = result["summary"]["bedrock"]
    assert usage["memory_calls"] == usage["agent_calls"] == 1
    assert usage["total_requests"] == len(sent) == 2
    assert [row["role"] for row in usage["roles"]] == ["memory_extract", "agent"]
    assert usage["standard_cost_usd"] == 0.0000352
    assert usage["estimated_cost_usd"] == 0.0000354
    assert usage["cache_savings_usd"] == -0.0000002
    assert usage["roles"][0]["cache_write_tokens"] == 8
    with sqlite3.connect(path) as db:
        rows = dict(db.execute("SELECT bucket, amount FROM spend"))
    assert rows["run:" + result["run_id"]] == 35400


def test_zero_run_limit_stops_before_sdk(client, api, monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(tmp_path / "budget.sqlite"))
    result = run(client)
    assert result["status"] == "failed" and api[0] == []
    assert result["summary"]["failure_code"] == "BUDGET_EXCEEDED"
    assert result["summary"].get("bedrock") is None
