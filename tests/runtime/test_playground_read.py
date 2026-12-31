"""Playground가 명시적으로 요청한 경우에만 읽기 전용 그래프를 실행한다."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from threading import Event
from uuid import UUID, uuid4

import pytest

from app.runtime import demo, router, runs

from .api_helpers import (
    HOST,
    issue,
    local_client,
    login,
    shared_client,
    stream_result,
    wait_for_run,
    web,
)
from .openai_helpers import call, response


def request(message="월요일 일정과 그 장소의 날씨 알려줘"):
    return {"message": message, "mode": "mock", "request_id": str(uuid4())}


def begin(client, body, **kwargs):
    reply = client.post("/runs/read", json=body, **kwargs)
    assert reply.status_code == 202
    assert reply.json()["agent_loop"] == "7c"
    return "/runs/" + reply.json()["run_id"]


def test_read_loop_uses_real_graph_but_only_registered_reads(client, monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("기존 그래프나 실제 모델을 사용했습니다.")

    monkeypatch.setattr(runs, "build_model", reject)
    body = request("화요일 일정과 그 장소의 날씨를 확인하고 흐리면 근처 카페도 찾아줘")
    path = begin(client, body)
    result = wait_for_run(client, path, "completed")
    assert "오전 10시 팀 회의" in result["message"]
    assert "부산 날씨는 흐림" in result["message"] and "부산 가상 카페" in result["message"]
    assert result["summary"]["tool_calls"] == 3
    assert result["approval"] is None
    assert begin(client, body) == path
    assert client.post("/runs", json=body).status_code == 409
    assert stream_result(client.get(path + "/events").text) == result
    replay = client.get(path + "/events", headers={"Last-Event-ID": "1"})
    assert not replay.text.startswith("id: 1\n")
    assert stream_result(replay.text) == result


def test_default_unchanged_and_same_id_cannot_cross_loops(client):
    body = request("월요일 일정")
    start = client.post("/runs", json=body)
    assert start.status_code == 202 and "agent_loop" not in start.json()
    assert client.post("/runs/read", json=body).status_code == 409
    result = wait_for_run(client, "/runs/" + start.json()["run_id"], "completed")
    assert "오후 2시 면접" in result["message"] and "agent_loop" not in result


def test_read_question_keeps_one_scope_and_one_run(proxy):
    with shared_client(proxy) as client:
        body = request("일정 알려줘")
        path = begin(client, body, headers=web())
        pending = wait_for_run(client, path, "waiting_clarification", headers=web())
        assert begin(client, body, headers=web()) == path
        question = pending["clarification"]
        choice = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
        answer = {"question_id": question["question_id"], "option_id": choice["id"]}
        assert client.get(path, headers=web("dev2")).status_code == 404
        assert client.get(path + "/events", headers=web("dev2")).status_code == 404
        for action in ("/answer", "/cancel"):
            assert client.post(path + action, json=answer, headers=web("dev2")).status_code == 404
        assert client.post(path + "/answer", json=answer, headers=web()).status_code == 200
        assert client.post(path + "/answer", json=answer, headers=web()).status_code == 409
        result = wait_for_run(client, path, "completed", headers=web())
        assert result["agent_loop"] == "7c"
        assert "팀 회의" in result["message"] and "면접" not in result["message"]
        assert result["summary"]["tool_calls"] == 1


def test_restart_only_recovers_default_waiting_run(monkeypatch):
    original = runs.memory_storage()

    @asynccontextmanager
    async def reopen():
        yield replace(runs.memory_storage(), store=original.store, saver=original.saver)

    monkeypatch.setattr(router, "open_storage", reopen)
    with local_client() as client:
        body = request("일정 알려줘")
        regular = client.post("/runs", json=body).json()["run_id"]
        default_path = "/runs/" + regular
        question = wait_for_run(client, default_path, "waiting_clarification")["clarification"]
        read_path = begin(client, request("일정 알려줘"))
        read_id = wait_for_run(client, read_path, "waiting_clarification")["run_id"]
        assert client.portal.call(original.store.aget, runs.RUNS, regular) is not None
        assert client.portal.call(original.store.aget, runs.RUNS, read_id) is None

    def forbid_restart(*args, **kwargs):
        pytest.fail("복원 시 모델을 호출했습니다.")

    monkeypatch.setattr(runs, "build_model", forbid_restart)
    monkeypatch.setattr(demo, "read_schedule", forbid_restart)
    with local_client() as client:
        assert client.get(read_path).status_code == 404
        resumed = wait_for_run(client, default_path, "waiting_clarification")
        assert resumed["clarification"] == question and "agent_loop" not in resumed
        assert set(client.app_state["runs"]) == {UUID(regular)}


def test_read_uses_selected_provider_and_meters_one_request(
    proxy, engine, api, budget_path, monkeypatch
):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    # 서버 기본값과 다른 모델을 선택한 경우에도 그 요청과 비용 주체만 사용한다.
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
    sent, responses = api
    body = request("월요일 일정") | {"mode": "openai"}
    plan = {"text": body["message"], "choices": ["월요일 일정"], "remainder": "none"}
    responses.append(response(call("ReadPlan", parts=[plan])))
    with shared_client(proxy) as client:
        login(client, issue(client))
        assert client.get("/config").json()["default_mode"] == "bedrock"
        origin = {"Origin": f"https://{HOST}"}
        path = begin(client, body, headers=origin)
        result = wait_for_run(client, path, "completed")
        assert result["mode"] == "openai" and "면접" in result["message"]
        assert begin(client, body, headers=origin) == path
        run = client.app_state["runs"][UUID(result["run_id"])]
        storage = client.app_state["storage"]
        assert run.storage.quotas is run.trace.usage.quotas is storage.quotas
        assert run.trace.usage.meter == (storage.usage, run.usage_key_id)
        assert len(sent) == 1 and [t["name"] for t in sent[0]["tools"]] == ["ReadPlan"]
        usage = client.get("/runs/usage").json()["total"]
        assert usage["requests"] == 1 and usage["total_tokens"] == 16


def test_read_rejects_writes_and_attachments_without_fallback(client):
    for extra in ({"voice": True}, {"files": [str(uuid4())]}, {"previous_run_id": str(uuid4())}):
        assert client.post("/runs/read", json=request() | extra).status_code == 422
    path = begin(client, request("월요일 일정 알려주고 치과에 전화해 줘"))
    result = wait_for_run(client, path, "failed")
    assert result["summary"]["tool_calls"] == result["summary"]["model_calls"] == 0
    assert result["approval"] is None and result["lookups"] == []


def test_read_cancel_during_planning_never_starts_a_lookup(client, monkeypatch):
    started = Event()

    async def block(*args, **kwargs):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(demo._SchedulePlanner, "ainvoke", block)
    body = request()
    path = begin(client, body)
    assert started.wait(3)
    assert begin(client, body) == path
    result = client.post(path + "/cancel").json()
    assert result["status"] == "cancelled" and result["summary"]["tool_calls"] == 0
    assert client.post(path + "/cancel").json() == result
