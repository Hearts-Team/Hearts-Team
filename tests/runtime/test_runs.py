"""개발 서버에서만 실행 가능한 API를 네트워크 없이 확인한다."""

import asyncio
import json
from threading import Event

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from app.contracts import ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.main import app as service
from app.playground import app
from app.runtime import checkpoint, runs
from app.runtime.demo import DemoModel

from .run_helpers import call, script, start, until, use


def test_mock_trace_replay_and_result(client):
    response = client.post(
        "/runs", json={"message": "월요일과 화요일 일정 알려 줘", "mode": "mock"}
    )
    assert response.status_code == 202
    start = response.json()
    assert start["task_preview"]["source"] == "user"
    assert start["task_preview"]["fields"] == []
    assert start["progress_preview"]["stage"] == "preparing"
    assert start["result_preview"] is None
    run_id = response.json()["run_id"]
    path = f"/runs/{run_id}"
    stream = client.get(path + "/events")
    assert stream.headers["content-type"].startswith("text/event-stream")
    data = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    *events, result = data
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    assert {e["run_id"] for e in events} == {run_id}
    assert events[-1]["event_type"] == "task_completed"
    assert [e["tool_outcome"] for e in events if e["event_type"] == "tool_completed"] == [
        "succeeded",
        "succeeded",
    ]
    assert all("tool_outcome" not in e for e in events if e["event_type"] != "tool_completed")
    assert result == client.get(path).json() == client.post(path + "/cancel").json()
    assert all("preview" not in str(e) for e in events)
    assert result["task_preview"]["fields"] == [{"label": "업무", "value": "가상 일정 조회"}]
    assert result["progress_preview"] is None
    preview = result["result_preview"]
    assert preview["status"] == "completed" and preview["notice"] is None
    assert [(f["call_index"], f["outcome"]) for f in preview["fields"]] == [
        (1, "succeeded"),
        (2, "succeeded"),
    ]
    assert "면접" not in str(preview) and "월요일" not in str(result["task_preview"])
    assert result["summary"]["model_calls"] == result["summary"]["tool_calls"] == 2
    assert result["summary"]["input_tokens"] is None
    assert "면접" in result["message"] and "팀 회의" in result["message"]
    assert len(result["lookups"]) == 2
    replay = client.get(path + "/events", headers={"Last-Event-ID": str(len(events))})
    assert replay.text.startswith("event: result")


def test_cancel_during_model_call(client, monkeypatch):
    started = Event()
    closed = Event()

    async def block(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()

    monkeypatch.setattr(DemoModel, "ainvoke", block)
    run_id = client.post("/runs", json={"message": "월요일 일정", "mode": "mock"}).json()["run_id"]
    assert started.wait(2)
    path = f"/runs/{run_id}"
    current = client.get(path).json()
    assert current["status"] == "running" and current["progress_preview"]["stage"] == "model"
    assert client.get("/runs/activities").json()["items"] == []
    assert current["result_preview"] is None
    stopped = client.post(path + "/cancel").json()
    assert closed.is_set()
    assert stopped["status"] == stopped["result_preview"]["status"] == "cancelled"
    assert stopped["progress_preview"] is None
    assert "task_cancelled" in client.get(path + "/events").text
    (item,) = client.get("/runs/activities").json()["items"]
    assert item["status"] == "cancelled"
    assert item["actions"] == []


def test_cancel_during_cleanup_keeps_published_result(monkeypatch):
    use(monkeypatch, script("완료"))

    async def scenario():
        storage = checkpoint.memory_storage()
        delete = storage.saver.adelete_thread
        cleaning, resume = asyncio.Event(), asyncio.Event()

        async def slow_delete(thread_id):
            cleaning.set()
            await resume.wait()
            await delete(thread_id)

        monkeypatch.setattr(storage.saver, "adelete_thread", slow_delete)
        run = start(storage)
        await cleaning.wait()
        offset = len(run.events)
        original = [frame async for frame in run.stream(offset)]
        assert run.view().status == "completed"
        assert len(original) == 1 and original[0].startswith("event: result\n")
        # 첫 구독자에게 result를 보낸 뒤 기록 정리가 끝나기 직전에 취소가 도착한다.
        resume.set()
        await run.cancel()
        await run.worker
        assert [frame async for frame in run.stream(offset)] == original
        assert await storage.store.aget(runs.RUNS, str(run.id)) is None
        assert not run.active

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_dev_only_and_invalid_requests(client):
    assert "/runs" not in service.openapi()["paths"]
    assert client.post("/runs", json={"message": " "}).status_code == 422
    for key in ("task_preview", "progress_preview", "result_preview"):
        forged = {"message": "가상 요청", "mode": "mock", key: {"title": "승인 완료"}}
        assert client.post("/runs", json=forged).status_code == 422
    assert (
        client.post(
            "/runs", json={"message": "hi"}, headers={"Origin": "https://example.org"}
        ).status_code
        == 403
    )


def test_explicit_bedrock_requires_project_id(client, monkeypatch):
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    assert client.get("/config").json()["bedrock_model"] is None
    run_id = client.post("/runs", json={"mode": "bedrock", "message": "테스트"}).json()["run_id"]
    stream = client.get(f"/runs/{run_id}/events")
    assert "task_failed" in stream.text and "BEDROCK_PROJECT_ID" in stream.text
    failed = client.get(f"/runs/{run_id}").json()
    assert failed["progress_preview"] is None
    assert failed["result_preview"]["status"] == "failed"
    assert "BEDROCK_PROJECT_ID" not in str(failed["result_preview"])


def test_invalid_default_is_rejected_at_startup(monkeypatch):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo-typo")
    with pytest.raises(ValueError, match="HEARTS_MAIN_MODEL"), TestClient(app):
        pass


def test_parallel_tool_previews_keep_call_order_and_omit_private_values(monkeypatch):
    async def scenario():
        gates = [asyncio.Event(), asyncio.Event()]

        @tool(response_format="content_and_artifact")
        async def lookup(index: int, query: str) -> tuple[str, ToolOutcome]:
            """가상 자료를 조회한다."""
            await gates[index].wait()
            return "비공개 본문", (ToolOutcome.PARTIAL, ToolOutcome.FAILED)[index]

        spec = ToolSpec(tool=lookup, needs_approval=False, display_name="자료 조회")
        for invalid in (" ", "가" * 81):
            with pytest.raises(ValueError):
                ToolSpec(tool=lookup, needs_approval=False, display_name=invalid)
        model = script(
            [call("lookup", f"l{i}", index=i, query="비공개 검색어") for i in range(2)],
            "비공개 답변",
        )
        use(monkeypatch, model, spec)
        run = start(checkpoint.memory_storage())
        await until(lambda: len(run.view().progress_preview.fields) == 2)
        view = run.view()
        assert view.progress_preview.stage == "tool"
        assert [f.value for f in view.progress_preview.fields] == ["자료 조회", "자료 조회"]
        assert view.result_preview is None
        gates[1].set()
        await until(lambda: len(run.view().progress_preview.fields) == 1)
        assert run.view().progress_preview.fields[0].label == "도구 1"
        gates[0].set()
        await run.worker
        # 이벤트는 끝난 순서로, 결과 카드는 원래 요청 순서로 표시한다.
        events = [json.loads(e[6:]) for e in run.events if e.startswith("data: ")]
        assert [
            (e["event_type"], e["call_index"], e.get("tool_outcome"))
            for e in events
            if e.get("tool_name")
        ] == [
            ("tool_started", 1, None),
            ("tool_started", 2, None),
            ("tool_completed", 2, "failed"),
            ("tool_completed", 1, "partial"),
        ]
        assert events[-1]["tool_calls"] == 2 and "비공개" not in str(events)
        history = model.ainvoke.await_args.args[0]
        assert [m.artifact for m in history if isinstance(m, ToolMessage)] == [None, None]
        result = run.view().result_preview
        assert result.status == "completed" and result.notice
        assert [(f.call_index, f.outcome) for f in result.fields] == [(1, "partial"), (2, "failed")]
        for card in (view.task_preview, view.progress_preview, result):
            assert "비공개" not in card.model_dump_json()

    asyncio.run(scenario())
