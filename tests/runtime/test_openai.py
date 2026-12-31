"""실제 OpenAI SDK가 생성하는 HTTP 요청을 네트워크 직전에서 확인한다."""

import asyncio
import json
import os
import sqlite3

import httpx
import pytest

from app.core import llm
from app.memory.retrieval import Selection

from .api_helpers import stream_result, wait_for_run
from .openai_helpers import call, message, mock_openai, response
from .openai_helpers import client as client
from .run_helpers import Bank, new_scope


def run(client, message="화요일 일정"):
    start = client.post("/runs", json={"message": message})
    assert start.status_code == 202
    stream = client.get(f"/runs/{start.json()['run_id']}/events")
    assert "offline-test" not in stream.text
    return stream_result(stream.text)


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
    view = wait_for_run(client, path, "waiting_clarification")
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


def test_local_key_survives_rejected_changes_until_deleted(client, monkeypatch):
    key, sent = "sk-proj-" + "synthetic_" * 3, []

    async def send(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(request=request, **response(message("확인했어요")))

    with mock_openai(monkeypatch, send):
        monkeypatch.setenv("OPENAI_API_KEY", "")
        monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_test")
        monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")

        assert client.put("/openai-key", json={"key": f" {key}\n"}).status_code == 204
        info = client.get("/config")
        assert key not in info.text
        assert info.json()["openai_model"] == "gpt-6.1-terra"
        assert info.json()["bedrock_model"] == "global.amazon.ergo-1.0"

        for invalid in ("", "wrong-synthetic-key", "sk-synthetic\nX-Header: value"):
            denied = client.put("/openai-key", json={"key": invalid})
            assert denied.status_code == 422
            assert "synthetic" not in denied.text
            assert os.environ["OPENAI_API_KEY"] == key

        origin = {"Origin": "https://example.org"}
        body = {"key": "sk-synthetic-other-site"}
        assert client.put("/openai-key", json=body, headers=origin).status_code == 403
        assert client.delete("/openai-key", headers=origin).status_code == 403
        assert os.environ["OPENAI_API_KEY"] == key

        start = client.post("/runs", json={"message": "안녕", "mode": "openai"})
        stream = client.get(f"/runs/{start.json()['run_id']}/events")
        assert "확인했어요" in stream.text and key not in stream.text
        assert set(sent) == {f"Bearer {key}"}

        assert client.delete("/openai-key").status_code == 204
        assert client.get("/config").json()["openai_model"] is None


def test_default_model_reads_requested_public_pages_once_with_row_limit(client, api, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", "keyword")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15095047")
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-only+key")
    pages = []

    def fetch(path, params, *, attempt):
        pages.append(int(params["pageNo"]))
        start = (pages[-1] - 1) * 5
        return [{"floor": str(start + n + 1), "private": "ignored"} for n in range(7)]

    monkeypatch.setattr("app.integration.connectors.public_data._get", fetch)
    name = "kr_icn_parking"
    sent, responses = api
    responses.extend(
        [
            response(call(name)),
            response(call(name, page=2) | {"call_id": "call_2", "id": "fc_2"}),
            response(message("조회 완료")),
        ]
    )
    start = client.post("/runs", json={"message": "인천공항 주차 현황 1~2페이지 알려줘"}).json()
    result = stream_result(client.get(f"/runs/{start['run_id']}/events").text)
    assert result["status"] == "completed" and pages == [1, 2]
    (tool,) = [t for t in sent[0]["tools"] if t["name"] == name]
    assert tool["parameters"]["properties"]["page"]["type"] == "integer"
    records = [
        json.loads(m["output"]) for m in sent[-1]["input"] if m["type"] == "function_call_output"
    ]
    assert [r["requested_page"] for r in records] == [1, 2]
    assert [row for r in records for row in r["rows"]] == [{"floor": str(i)} for i in range(1, 11)]
    assert "fixture-only+key" not in str(sent)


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
        (429, "rate_limit_exceeded", "OPENAI_THROTTLED"),
        (429, "insufficient_quota", "OPENAI_QUOTA"),
        (429, "billing_hard_limit_reached", "OPENAI_QUOTA"),
        (503, "service_unavailable", "MODEL_UNAVAILABLE"),
        (401, "invalid_api_key", "OPENAI_ACCESS"),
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
    if status == 429:
        assert not {"cost_nano_usd", "input_tokens", "output_tokens"} & attempt.keys()
    if code == "rate_limit_exceeded":
        assert (attempt["status"], attempt["error_code"]) == ("throttled", "OPENAI_THROTTLED")
    else:
        assert (attempt["status"], attempt["error_code"]) == ("failed", failure)


def test_transient_limit_keeps_the_hold_without_replaying_tool_or_model(
    client, api, monkeypatch, budget_path
):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.setattr("app.runtime.runs.BEDROCK_THROTTLE_DELAYS", (0,))
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_THROTTLE_DELAYS", (0,))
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
    assert result["status"] == "failed" and len(result["lookups"]) == 1
    assert result["summary"]["failure_code"] == "OPENAI_THROTTLED"
    usage = result["summary"]["bedrock"]
    assert usage["total_requests"] == len(sent) == 2 and len(responses) == 1
    assert usage["retries"] == usage["roles"][0]["retries"] == 0 and usage["agent_calls"] == 2
    assert usage["estimated_cost_usd"] is None
    with sqlite3.connect(budget_path) as db:
        ((held,),) = db.execute("SELECT amount FROM open_reservations WHERE pending=1")
        total = dict(db.execute("SELECT bucket, amount FROM spend"))["run:" + result["run_id"]]
        assert held > 0 and total == 32_000 + held


def test_openai_outage_after_tool_stops_without_repeating_the_answer(
    client, api, monkeypatch, run_logs
):
    monkeypatch.setattr("app.runtime.runs.BEDROCK_THROTTLE_DELAYS", (0,))
    sent, responses = api
    responses.extend(
        [
            response(call("get_schedule", day="화요일")),
            {"status_code": 503, "json": {"error": {"message": "offline-test"}}},
            response(message("회의")),
        ]
    )
    result = run(client)
    assert result["status"] == "failed" and len(result["lookups"]) == 1
    assert result["summary"]["failure_code"] == "MODEL_UNAVAILABLE"
    assert len(sent) == 2 and len(responses) == 1
    attempts = [e for e in run_logs() if e["stage"] == "llm"]
    assert [(e["attempt"], e["status"], e.get("error_code")) for e in attempts] == [
        (1, "completed", None),
        (1, "failed", "MODEL_UNAVAILABLE"),
    ]
    usage = result["summary"]["bedrock"]
    assert usage["retries"] == 0 and usage["agent_calls"] == 2
    assert usage["estimated_cost_usd"] is None  # 503은 과금 여부를 모른다.


def test_openai_mail_outage_does_not_repeat_or_change_the_next_request(client, api, monkeypatch):
    from unittest.mock import AsyncMock

    from app.proactivity.detection import Meaning, ModelUnavailable, ask, track_usage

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
                call("Meaning", steering=False, needed=False, what="광고", clues="", deadline=None)
            ),
        ]
    )
    wait = AsyncMock()

    async def batch():
        with track_usage() as usage:
            with pytest.raises(ModelUnavailable) as failed:
                await ask(None, Meaning, [("human", "일정")], wait)
            assert "offline-test" not in str(failed.value)
            assert len(sent) == 1 and len(responses) == 1
            second = await ask(None, Meaning, [("human", "광고")], wait)
            assert second.what == "광고" and not second.needed
        return usage.summary()

    summary = asyncio.run(batch())
    wait.assert_not_awaited()
    assert [r["model"] for r in sent] == ["gpt-6-luna"] * 2
    assert all(r["max_output_tokens"] == 8192 for r in sent)
    assert sent[0]["input"] != sent[1]["input"]
    assert sent[0]["tools"] == sent[1]["tools"]
    assert summary.roles[0].role == "mail_classify"
    assert (summary.agent_calls, summary.total_requests, summary.retries) == (2, 2, 0)
    assert summary.estimated_cost_usd is None


@pytest.mark.parametrize(
    "fault", ["envelope", "incomplete", "in_progress", "details", "refusal", "duplicate", "invalid"]
)
def test_incomplete_mail_rejects_a_parseable_answer_but_counts_usage(
    client, api, monkeypatch, fault
):
    from app.proactivity.detection import Meaning, UnknownReason, ask, track_usage

    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"mail_classify":"openai"}')
    sent, responses = api
    choice = call("Meaning", steering=False, needed=True, what="일정", clues="", deadline=None)
    if fault in ("envelope", "details"):
        status = "incomplete" if fault == "envelope" else "completed"
        reply = response(choice, status=status, incomplete_details={"reason": "max_output_tokens"})
    elif fault == "refusal":
        refused = message("") | {"content": [{"type": "refusal", "refusal": "offline"}]}
        reply = response(refused, choice)
    elif fault in ("duplicate", "invalid"):
        other = choice | {"id": "fc_2", "call_id": "call_2"}
        if fault == "invalid":
            other["arguments"] = "{"
        reply = response(choice, other)
    else:
        reply = response(choice | {"status": fault})
    responses.append(reply)

    async def classify():
        with track_usage() as usage:
            result = await ask(None, Meaning, [("human", "일정")])
            expected = UnknownReason.CUT_OFF if fault == "envelope" else UnknownReason.NO_RESPONSE
            assert result is expected
        return usage.summary()

    summary = asyncio.run(classify())
    assert len(sent) == 1 and sent[0]["tools"][0]["name"] == "Meaning"
    assert (summary.agent_calls, summary.total_requests, summary.retries) == (1, 1, 0)
    assert (summary.input_tokens, summary.output_tokens) == (12, 4)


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


def test_cancelling_run_stops_both_memory_transports_but_keeps_unknown_cost(
    monkeypatch, budget_path
):
    from contextlib import closing
    from uuid import uuid4

    from app.contracts import Memory
    from app.core.quota import QuotaManager
    from app.memory.store import MemoryStore
    from app.runtime import checkpoint, runs

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    started, closed = asyncio.Event(), asyncio.Event()
    sent, stopped = [], []

    # 전송 직전의 잔액 읽기는 쓰기 잠금을 기다리지 않는다. 두 요청이 실제 예약을
    # 모두 확정한 뒤 전송을 진행해, 둘 다 응답을 기다리는 중에 취소한다.
    confirmed = asyncio.Barrier(2)
    start = QuotaManager.start

    async def start_together(self, *args, **kwargs):
        result = await start(self, *args, **kwargs)
        await confirmed.wait()
        return result

    monkeypatch.setattr(QuotaManager, "start", start_together)

    async def send(request):
        name = json.loads(request.content)["tools"][0]["name"]
        sent.append(name)
        if len(sent) == 2:
            started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.append(name)
            if len(stopped) == 2:
                closed.set()

    async def scenario():
        storage = checkpoint.memory_storage()
        scope = new_scope()
        await MemoryStore(storage.store, scope).remember(
            uuid4(), [Memory(text="친구는 고수를 싫어한다.", source="chat:friend")]
        )
        run = runs.Run("저녁 장소를 추천해 줘.", "openai", scope, storage=storage)
        try:
            await asyncio.wait_for(started.wait(), 3)
        finally:
            await run.cancel()
        await asyncio.wait_for(closed.wait(), 1)
        assert sorted(sent) == sorted(stopped) == ["Extraction", "Selection"]
        view = run.view()
        assert view.status == "cancelled"
        assert view.summary is not None
        usage = view.summary.bedrock
        assert usage is not None and usage.total_requests == usage.memory_calls == 2
        assert usage.retries == 0 and usage.estimated_cost_usd is None
        with closing(sqlite3.connect(budget_path)) as db:
            spent = dict(db.execute("SELECT bucket, amount FROM spend"))[f"run:{run.id}"]
            pending = db.execute("SELECT amount FROM open_reservations WHERE pending=1").fetchall()
        assert len(pending) == 2
        assert spent == sum(amount for (amount,) in pending) > 0

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())


def test_cancelled_openai_stream_keeps_slot_until_transport_closes(monkeypatch):
    from app.core.bedrock_limiter import BedrockQueueTimeout, shared_limiter

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    started, closing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def send(request):
        assert json.loads(request.content)["stream"]
        started.set()
        try:
            await asyncio.Future()
        finally:
            closing.set()
            await finish.wait()

    async def scenario():
        limiter = shared_limiter()
        stream = llm.create_openai_model().astream("일정 안내")
        first = asyncio.ensure_future(anext(stream))
        await asyncio.wait_for(started.wait(), 3)
        first.cancel()
        try:
            await asyncio.wait({first}, timeout=1)
            assert first.cancelled()
            await asyncio.wait_for(closing.wait(), 1)
            limiter.timeout = 0.05
            with pytest.raises(BedrockQueueTimeout):
                async with limiter.request("other"):
                    pytest.fail("정리 중인 전송의 자리를 사용했습니다.")
        finally:
            finish.set()
        limiter.timeout = 1
        async with limiter.request("other") as wait:
            assert await wait(asyncio.sleep(0, result="ok")) == "ok"

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())


def test_cancel_after_read_before_consumer_keeps_slot_through_close(monkeypatch):
    from contextlib import closing as close_ledger
    from uuid import uuid4

    from app.core.bedrock_limiter import BedrockQueueTimeout, shared_limiter
    from app.core.key_usage import UsageLedger
    from app.core.usage import UsageTracker, using

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    closing, finish = asyncio.Event(), asyncio.Event()
    tracker, key = UsageTracker(), uuid4()
    consumer: asyncio.Future
    calls = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = {
                "type": "response.completed",
                "sequence_number": 1,
                "response": response(message("미전달"))["json"],
            }
            # 실제 SDK의 송신 훅을 거쳐 사용량을 읽되 소비자가 조각을 받기 직전에 취소한다.
            asyncio.get_running_loop().call_soon(consumer.cancel)
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            pytest.fail("취소 후 응답을 다시 읽었습니다.")

        async def aclose(self):
            calls.append("closing")
            closing.set()
            await finish.wait()
            calls.append("closed")

    async def send(request):
        assert json.loads(request.content)["stream"]
        calls.append("send")
        return httpx.Response(
            200, request=request, headers={"content-type": "text/event-stream"}, stream=Body()
        )

    async def scenario():
        nonlocal consumer
        limiter = shared_limiter()
        stream = llm.create_openai_model().astream("가상 일정")
        consumer = asyncio.ensure_future(anext(stream))
        try:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(consumer, 3)
            await asyncio.wait_for(closing.wait(), 1)
            limiter.timeout = 0.05
            with pytest.raises(BedrockQueueTimeout):
                async with limiter.request("other"):
                    pytest.fail("읽기 취소 직후 전송 자리가 풀렸습니다.")
        finally:
            finish.set()
        limiter.timeout = 1
        async with limiter.request("other") as wait:
            assert await wait(asyncio.sleep(0, result="ok")) == "ok"

    with close_ledger(UsageLedger()) as ledger, using(tracker), mock_openai(monkeypatch, send):
        tracker.meter = ledger, key
        asyncio.run(scenario())
        assert calls == ["send", "closing", "closed"]
        summary = ledger.report(1, key)[0].total
        assert summary.requests == 1 and summary.total_tokens == 16
        assert summary.missing_usage_requests == 0


def test_cancel_during_json_close_settles_usage_without_delivering_answer(monkeypatch):
    from contextlib import closing
    from uuid import uuid4

    from app.core.key_usage import UsageLedger
    from app.core.usage import UsageTracker, using

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.delenv("HEARTS_LLM_BUDGET_PATH", raising=False)
    started, release = asyncio.Event(), asyncio.Event()
    key = uuid4()
    tracker = UsageTracker()
    history = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield json.dumps(response(message("전달하면 안 되는 답"))["json"]).encode()

        async def aclose(self):
            started.set()
            await release.wait()
            history.append("closed")

    async def send(request):
        history.append("send")
        return httpx.Response(
            200, request=request, headers={"content-type": "application/json"}, stream=Body()
        )

    async def scenario():
        with using(tracker):
            task = asyncio.create_task(llm.create_openai_model().ainvoke("가상 질문"))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            # 취소가 SDK와 정산기에 도착한 뒤에만 닫기를 끝낸다.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        assert history == ["send", "closed"]

    with closing(UsageLedger()) as ledger, mock_openai(monkeypatch, send):
        tracker.meter = ledger, key
        asyncio.run(scenario())
        total = ledger.report(1, key)[0].total
        assert total.requests == 1 and total.total_tokens == 16
        assert total.missing_usage_requests == 0 and total.estimated_cost_usd is not None


@pytest.mark.parametrize("complete", [False, True])
def test_cancelling_during_automatic_http_close_does_not_interrupt_it(monkeypatch, complete):
    from app.core import gateway
    from app.core.bedrock_limiter import BedrockQueueTimeout, shared_limiter
    from app.core.config import ModelRole
    from app.core.usage import UsageTracker

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    closing, finish = asyncio.Event(), asyncio.Event()
    calls = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = {
                "type": "response.output_text.delta",
                "sequence_number": 1,
                "item_id": "msg_1",
                "content_index": 0,
                "output_index": 0,
                "delta": "가상 응답",
                "logprobs": [],
            }
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            if complete:
                event = {
                    "type": "response.completed",
                    "sequence_number": 2,
                    "response": response(message("가상 응답"))["json"],
                }
                yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()

        async def aclose(self):
            calls.append("closing")
            closing.set()
            await finish.wait()
            calls.append("closed")

    async def send(request):
        calls.append("send")
        return httpx.Response(
            200, request=request, headers={"content-type": "text/event-stream"}, stream=Body()
        )

    async def scenario():
        tracker = UsageTracker()
        limiter = shared_limiter()
        task = asyncio.create_task(
            gateway.stream(
                role=ModelRole.ANSWER,
                model=llm.create_openai_model(),
                messages=["가상 일정"],
                context=tracker,
                on_chunk=lambda chunk: None,
            )
        )
        try:
            await asyncio.wait_for(closing.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            limiter.timeout = 0.05
            with pytest.raises(BedrockQueueTimeout):
                async with limiter.request("other"):
                    pytest.fail("HTTP 연결이 닫히기 전에 다음 전송이 시작됐습니다.")
        finally:
            finish.set()
        limiter.timeout = 1
        async with limiter.request("other"):
            assert calls == ["send", "closing", "closed"]
        summary = tracker.summary()
        assert summary is not None and summary.total_requests == 1
        assert summary.input_tokens == (12 if complete else None)

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())


def test_consumer_failure_closes_partial_stream_before_slot_reuse(monkeypatch):
    from app.core import gateway
    from app.core.bedrock_limiter import BedrockQueueTimeout, shared_limiter
    from app.core.config import ModelRole
    from app.core.usage import UsageTracker

    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setattr("app.core.bedrock_limiter.BEDROCK_CONCURRENCY", 1)
    closing, finish = asyncio.Event(), asyncio.Event()
    seen = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            event = {
                "type": "response.output_text.delta",
                "sequence_number": 1,
                "item_id": "msg_1",
                "content_index": 0,
                "output_index": 0,
                "delta": "첫 조각",
                "logprobs": [],
            }
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
            pytest.fail("소비자가 중단한 뒤 다시 읽었습니다.")

        async def aclose(self):
            closing.set()
            await finish.wait()

    async def send(request):
        return httpx.Response(
            200, request=request, headers={"content-type": "text/event-stream"}, stream=Body()
        )

    def stop(chunk):
        seen.append(chunk.text)
        raise ValueError("consumer stopped")

    async def scenario():
        limiter = shared_limiter()
        tracker = UsageTracker()
        task = asyncio.create_task(
            gateway.stream(
                role=ModelRole.ANSWER,
                model=llm.create_openai_model(),
                messages=["가상 일정"],
                context=tracker,
                on_chunk=stop,
                delays=(0,),
            )
        )
        try:
            await asyncio.wait_for(closing.wait(), 3)
            assert not task.done()
            limiter.timeout = 0.05
            with pytest.raises(BedrockQueueTimeout):
                async with limiter.request("other"):
                    pytest.fail("응답을 닫기 전에 다음 요청이 시작됐습니다.")
        finally:
            finish.set()
        with pytest.raises(ValueError, match="consumer stopped"):
            await task
        assert seen == ["첫 조각"]
        summary = tracker.summary()
        assert summary is not None and summary.total_requests == 1
        assert summary.input_tokens is None
        limiter.timeout = 1
        async with limiter.request("other") as wait:
            assert await wait(asyncio.sleep(0, result="ok")) == "ok"

    with mock_openai(monkeypatch, send):
        asyncio.run(scenario())


def test_openai_resumes_after_approval_without_repeating_tool(
    client, api, monkeypatch, budget_path
):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_select":"luna"}')
    from app.contracts import ApprovalStatus
    from app.runtime import checkpoint, runs

    sent, responses = api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    first, second = response(call("pay", amount=3)), response(message("완료"))
    first["json"]["usage"]["input_tokens_details"]["cache_write_tokens"] = 4
    second["json"]["usage"]["input_tokens_details"]["cached_tokens"] = 8
    responses.extend([first, second])

    async def scenario():
        storage = checkpoint.memory_storage()
        scope = new_scope()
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
        with sqlite3.connect(budget_path) as db:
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


def test_memory_is_billed_to_same_run_before_main_model(client, api, monkeypatch, budget_path):
    sent, responses = api
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_extract":"luna"}')
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    memory = response(call("Extraction", remember=[], forget=[], asked=False), model="gpt-6-luna")
    memory["json"]["usage"]["input_tokens_details"]["cache_write_tokens"] = 8
    responses.extend([memory, response(message("완료"))])
    result = run(client, "화요일 일정. 나는 오전 회의를 선호해.")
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
    with sqlite3.connect(budget_path) as db:
        rows = dict(db.execute("SELECT bucket, amount FROM spend"))
    assert rows["run:" + result["run_id"]] == 35400


def test_read_only_schedule_bills_only_the_answer(client, api, monkeypatch, budget_path):
    sent, responses = api
    monkeypatch.setenv("HEARTS_MEMORY", "1")
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"memory_extract":"luna"}')
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "1")
    responses.append(response(message("완료")))
    result = run(client, "화요일 일정")
    assert result["status"] == "completed" and result["message"] == "완료"
    assert [r["model"] for r in sent] == ["gpt-6.1-terra"]
    usage = result["summary"]["bedrock"]
    assert usage["memory_calls"] == 0
    assert usage["agent_calls"] == usage["total_requests"] == 1
    assert [row["role"] for row in usage["roles"]] == ["agent"]
    assert usage["estimated_cost_usd"] == 0.000032
    with sqlite3.connect(budget_path) as db:
        rows = dict(db.execute("SELECT bucket, amount FROM spend"))
    assert rows["run:" + result["run_id"]] == 32000


def test_zero_run_limit_stops_before_sdk(client, api, monkeypatch, budget_path):
    monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")
    result = run(client)
    assert result["status"] == "failed" and api[0] == []
    assert result["summary"]["failure_code"] == "BUDGET_EXCEEDED"
    assert result["summary"].get("bedrock") is None


def test_planned_reads_reach_the_sdk_and_return_only_verified_progress(client, api):
    sent, responses = api
    steps = [
        {"goal": "첫째 날 확인", "tool": "get_schedule", "after": []},
        {"goal": "둘째 날과 비교", "tool": "get_schedule", "after": [1]},
    ]
    responses.extend(
        [
            response(call("plan_task", steps=steps)),
            response(call("get_schedule", day="월요일") | {"id": "fc_2", "call_id": "call_2"}),
            response(message("확인하지 않은 둘째 날도 끝냈습니다.")),
            response(call("get_schedule", day="화요일") | {"id": "fc_3", "call_id": "call_3"}),
            response(message("두 날을 비교했어요.")),
        ]
    )
    result = run(client, "월요일 일정을 읽고 화요일 일정과 비교해줘")
    assert result["status"] == "completed"
    assert result["message"] == "두 날을 비교했어요."
    assert result["summary"]["tool_calls"] == 2
    assert result["summary"]["model_calls"] == len(sent) == 5
    assert [field["value"] for field in result["task_preview"]["fields"]] == [
        "가상 일정 조회 · 성공",
        "가상 일정 조회 · 성공",
    ]
    assert "첫째 날 확인" not in str(result)
    schema = next(tool["parameters"] for tool in sent[0]["tools"] if tool["name"] == "plan_task")
    assert schema["required"] == ["steps"]
    item = schema["properties"]["steps"]["items"]
    assert item["properties"]["tool"]["enum"] == ["get_schedule"]
    assert "확인하지 않은 둘째" not in str(sent[-1])
    assert "2 pending" in str(sent[-2])
    assert "2 succeeded" in str(sent[-1])
