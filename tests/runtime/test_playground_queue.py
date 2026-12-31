"""Playground에서 선택한 7a의 HTTP 실행과 격리된 PostgreSQL의 실제 Worker 기록을 대조한다."""

import asyncio
import json
from threading import Event
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row

from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID
from app.developer_openapi import SCHEMA_PATH
from app.runtime.demo import DemoModel
from app.runtime.queue.commands import Registry
from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.pool import WorkerPool
from tools.memory_lab import db

from .api_helpers import issue, local_client, shared_client, stream_result, wait_for_run
from .openai_helpers import call as model_call
from .openai_helpers import message, response
from .queue.helpers import clear
from .run_helpers import DATABASE, Bank, call, script, use
from .test_playground_websocket import connect, result, snapshot

QUEUE = "/runs/queue"


def request(message="월요일 일정", **options):
    return {
        "message": message,
        "mode": "mock",
        "request_id": str(uuid4()),
        "runtime": "7a",
        **options,
    }


def begin(client, body):
    reply = client.post(QUEUE, json=body)
    assert reply.status_code == 202
    view = reply.json()
    assert view["runtime"] == "7a"
    assert view.get("agent_loop") == body.get("agent_loop")
    return "/runs/" + view["run_id"]


def has_queue(conn):
    return conn.execute("SELECT to_regclass('runtime.rt_task')").fetchone()[0] is not None


@pytest.fixture
def postgres(reopen):
    if not (state := db.disposable_state()):
        pytest.skip("memory_lab db test의 일회용 PostgreSQL 필요")

    async def reset_queue(conn):
        # 첫 실행에서 서버가 직접 스키마를 만들도록 준비 과정에서 setup을 부르지 않는다.
        if has_queue(conn):
            async with reopen() as storage:
                await clear(JobQueue(storage.store.conn, Registry()))

    with db.connect(state, DATABASE) as conn:
        asyncio.run(reset_queue(conn))
        try:
            yield conn
        finally:
            asyncio.run(reset_queue(conn))


def turns(postgres):
    with postgres.cursor(row_factory=dict_row) as cur:
        cur.execute("""
            SELECT task_id, handler, request, state, entry_id, settled, released
            FROM runtime.rt_task
            LEFT JOIN runtime.rt_run USING (task_id)
            LEFT JOIN runtime.rt_ticket USING (run_id)
            """)
        return cur.fetchall()


def assert_completed_turns(postgres, body, count):
    rows = turns(postgres)
    assert len({row["task_id"] for row in rows}) == len(rows) == count
    for row in rows:
        assert row["handler"] == "playground.turn@1"
        assert UUID(row["request"]["input_id"]) != UUID(body["request_id"])
        assert body["message"] not in str(row["request"])
        assert row["state"] == "ended" and row["entry_id"] and row["settled"] and row["released"]


def test_queue_requires_postgres_without_changing_the_default(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with local_client() as client:
        assert client.get("/config").json()["runtime_7a"] is False
        body = request()
        assert client.post(QUEUE, json=body).status_code == 503
        assert not client.app_state["runs"]
        del body["runtime"]
        start = client.post("/runs", json=body)
        assert start.status_code == 202 and "runtime" not in start.json()
        view = wait_for_run(client, "/runs/" + start.json()["run_id"], "completed")
        assert "면접" in view["message"] and "runtime" not in view


def test_queue_is_web_only(proxy, engine, monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with shared_client(proxy) as client:
        auth = {"X-API-Key": issue(client)["api_key"]}
        assert "/api" + QUEUE not in client.get(SCHEMA_PATH).json()["paths"]
        assert "runtime_7a" not in client.get("/api/config", headers=auth).raise_for_status().json()
        assert client.post("/api" + QUEUE, headers=auth, json=request()).status_code in {404, 405}
        assert client.post("/api/runs", headers=auth, json=request()).status_code == 422
        assert not client.app_state["runs"]


@pytest.mark.runtime_db
def test_queue_rejects_invalid_options_before_registration(postgres, gateway_api, budget_path):
    with local_client() as client:
        body = request()
        for field in ("message", "mode", "request_id", "runtime"):
            incomplete = body.copy()
            del incomplete[field]
            assert client.post(QUEUE, json=incomplete).status_code == 422
        for change in (
            {"request_id": "invalid"},
            {"runtime": "unknown"},
            {"agent_loop": "unknown"},
            {"agent_loop": "7c", "previous_run_id": str(uuid4())},
            {"llm_gateway": "luna"},
            {"mode": "openai", "llm_gateway": "hybrid"},
            {"mode": "openai", "llm_gateway": "unknown"},
            {"files": [str(uuid4())]},
            {"voice": True},
            {"mobile": {}},
        ):
            assert client.post(QUEUE, json=body | change).status_code == 422
        assert client.post("/runs", json=body).status_code == 422
        del body["runtime"]
        start = client.post("/runs", json=body)
        assert start.status_code == 202 and "runtime" not in start.json()
        wait_for_run(client, "/runs/" + start.json()["run_id"], "completed")
        assert client.post(QUEUE, json=body | {"runtime": "7a"}).status_code == 409
    assert not gateway_api[0]
    assert not has_queue(postgres) or not turns(postgres)


@pytest.mark.runtime_db
@pytest.mark.parametrize("read", [False, True])
def test_one_worker_turn_per_question_and_answer_across_transports(postgres, read):
    body = request("일정 알려줘")
    regular = {"message": body["message"], "request_id": body["request_id"], "mode": "mock"}
    if read:
        body["agent_loop"] = "7c"
    with local_client() as client:
        assert client.get("/config").json()["runtime_7a"] is True
        path = begin(client, body)
        view = wait_for_run(client, path, "waiting_clarification", timeout=10)
        assert view["runtime"] == "7a" and begin(client, body) == path
        route = "/runs/read" if read else "/runs"
        assert client.post(route, json=regular).status_code == 409
        question = view["clarification"]
        choice = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
        answer = {"question_id": question["question_id"], "option_id": choice["id"]}
        with connect(client) as socket:
            ids, _ = snapshot(socket, view["run_id"], "waiting_clarification")
            assert client.post(path + "/answer", json=answer).status_code == 200
            assert client.post(path + "/answer", json=answer).status_code == 409
            result(socket, ids, "completed")
        final = wait_for_run(client, path, "completed")
        assert final["runtime"] == "7a" and final.get("agent_loop") == body.get("agent_loop")
        assert "팀 회의" in final["message"] and final["summary"]["tool_calls"] == 1
        assert client.get(path + "/timeline").json()["view"] == final
        replay = client.get(path + "/events", headers={"Last-Event-ID": "1"})
        assert not replay.text.startswith("id: 1\n")
        assert stream_result(replay.text) == final
        assert begin(client, body) == path
    assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
def test_queue_preserves_pending_approval_over_restart(postgres, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=3)], "처리 완료"), bank.spec())
    body = request("가상 이체")
    with local_client() as client:
        path = begin(client, body)
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
    assert not bank.sent
    assert_completed_turns(postgres, body, 1)

    with local_client() as client:
        pending = wait_for_run(client, path, "waiting_approval")
        assert pending["runtime"] == "7a" and pending["approval"] == approval
        assert begin(client, body) == path and not bank.sent
        decision = {"approval_id": approval["approval_id"], "approve": True}
        assert client.post(path + "/decision", json=decision).status_code == 200
        assert client.post(path + "/decision", json=decision).status_code == 409
        final = wait_for_run(client, path, "completed", timeout=10)
        assert final["runtime"] == "7a" and final["message"] == "처리 완료"
    assert len(bank.sent) == 1
    assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
def test_cancel_stops_the_running_worker_without_a_second_turn(postgres, monkeypatch):
    started, closed = Event(), Event()

    async def block(*args, **kwargs):
        started.set()
        try:
            await asyncio.wait_for(asyncio.Future(), timeout=10)
        finally:
            closed.set()

    monkeypatch.setattr(DemoModel, "ainvoke", block)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        assert started.wait(5)
        (active,) = turns(postgres)
        assert active["state"] == "busy" and active["entry_id"]
        assert not active["settled"] and not active["released"]
        assert begin(client, body) == path
        stopped = client.post(path + "/cancel").raise_for_status().json()
        assert closed.wait(5) and stopped["status"] == "cancelled"
        assert stopped["runtime"] == "7a" and stopped["summary"]["tool_calls"] == 0
        assert client.post(path + "/cancel").json() == stopped
        assert stream_result(client.get(path + "/events").text) == stopped
    (ended,) = turns(postgres)
    assert ended["task_id"] == active["task_id"] and ended["state"] == "ended" and ended["released"]


@pytest.fixture
def gateway_api(api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "openai")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.delenv("HEARTS_MEMORY", raising=False)
    return api


@pytest.mark.runtime_db
def test_queue_continues_a_regular_conversation_with_the_chosen_gateway(postgres, gateway_api):
    sent, replies = gateway_api
    replies.append(response(message("가상 도서관은 월요일에 쉬어요."), model=OPENAI_MODEL_ID))
    replies.append(response(message("화요일에 방문하세요."), model=LUNA_MODEL_ID))
    with local_client() as client:
        regular = {"message": "가상 도서관 휴관일은?", "mode": "openai", "request_id": str(uuid4())}
        start = client.post("/runs", json=regular).raise_for_status().json()
        first = wait_for_run(client, "/runs/" + start["run_id"], "completed", timeout=10)
        assert "runtime" not in first
        body = request(
            "그럼 언제 갈까요?", mode="openai", llm_gateway="luna", previous_run_id=first["run_id"]
        )
        final = wait_for_run(client, begin(client, body), "completed", timeout=10)
        assert final["llm_gateway"] == "luna" and final["runtime"] == "7a"
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, LUNA_MODEL_ID]
    assert first["message"] in json.dumps(sent[1]["input"], ensure_ascii=False)
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_queue_keeps_7c_hybrid_model_and_usage(postgres, gateway_api, budget_path):
    sent, replies = gateway_api
    body = request(mode="openai", agent_loop="7c", llm_gateway="hybrid")
    part = {"text": body["message"], "choices": ["월요일 일정"], "remainder": "none"}
    plan = model_call("ReadPlan", parts=[part], review={"code": "none", "targets": []})
    replies.append(response(plan, model=LUNA_MODEL_ID))
    with local_client() as client:
        path = begin(client, body)
        final = wait_for_run(client, path, "completed", timeout=10)
        assert final["llm_gateway"] == "hybrid" and final["runtime"] == "7a"
        assert "면접" in final["message"] and final["summary"]["bedrock"]["total_requests"] == 1
        assert begin(client, body) == path
        assert client.post(QUEUE, json=body | {"llm_gateway": "luna"}).status_code == 409
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_interrupted_worker_is_not_replayed_on_restart(postgres, monkeypatch):
    entered = Event()
    calls = []

    async def block(*args, **kwargs):
        calls.append(1)
        entered.set()
        await asyncio.wait_for(asyncio.Future(), timeout=10)

    monkeypatch.setattr(DemoModel, "ainvoke", block)
    with local_client() as client:
        path = begin(client, request())
        assert entered.wait(5)
    with local_client() as client:
        failed = wait_for_run(client, path, "failed")
        assert failed["runtime"] == "7a" and "다시 실행하지 않았습니다" in failed["message"]
    assert calls == [1]
    assert len(turns(postgres)) == 1


@pytest.mark.runtime_db
def test_cancel_waiting_turn_before_dispatch(postgres, monkeypatch):
    admitted = Event()
    direct = JobQueue.direct

    async def notify(self, *args, **kwargs):
        receipt = await direct(self, *args, **kwargs)
        admitted.set()
        return receipt

    async def pause(self):
        while not self._stopping:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(JobQueue, "direct", notify)
    monkeypatch.setattr(WorkerPool, "_dispatch", pause)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        assert admitted.wait(5)
        assert client.get(path).json()["progress_preview"]["stage"] == "queued"
        assert begin(client, body) == path
        assert client.post(path + "/cancel").raise_for_status().json()["status"] == "cancelled"
    (ended,) = turns(postgres)
    assert ended["state"] == "ended" and ended["entry_id"] is None


@pytest.mark.runtime_db
def test_queue_setup_failure_does_not_start_or_block_default(postgres, monkeypatch):
    async def unavailable(self):
        raise RuntimeError("private queue failure")

    monkeypatch.setattr(JobQueue, "setup", unavailable)
    with local_client() as client:
        body = request()
        unavailable = client.post(QUEUE, json=body)
        assert unavailable.status_code == 503 and "private" not in unavailable.text
        assert not client.app_state["runs"]
        del body["runtime"]
        normal = client.post("/runs", json=body).raise_for_status().json()
        assert "runtime" not in normal
        wait_for_run(client, "/runs/" + normal["run_id"], "completed")
    assert not has_queue(postgres) or not turns(postgres)
