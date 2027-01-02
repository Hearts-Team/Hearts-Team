"""Playground와 Android의 7a 실행을 격리된 PostgreSQL의 Worker 기록과 대조한다."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from langgraph.store.memory import InMemoryStore
from psycopg.rows import dict_row
from starlette.websockets import WebSocketDisconnect

from app.contracts import ToolResult
from app.core.config import LUNA_MODEL_ID, OPENAI_MODEL_ID
from app.core.developer_keys import digest, keys
from app.core.key_usage import UsageLedger
from app.core.quota import QuotaManager
from app.core.send_guard import check_input
from app.core.worker import active_turn
from app.developer_openapi import SCHEMA_PATH
from app.integration.venues import Book, FixtureRequest
from app.interaction.phone import PhoneService, phone_tool
from app.playground import scope_for
from app.runtime import clarification, demo, queued_turn, runs
from app.runtime.checkpoint import RUNS
from app.runtime.demo import DemoModel
from app.runtime.queue.commands import Decision, Handler, Producer, Registry, Rejected, Request
from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.pool import WorkerPool
from app.runtime.queue.receipts import Intake
from app.runtime.queued_turn import _Jobs, erase_turns
from app.runtime.resume_turn import ResumeWrite, WaitConflict
from app.runtime.worker_turn import TurnLease
from app.websocket_v1.playground import WINDOW
from tools.memory_lab import db

from .api_helpers import (
    HOST,
    expire_keys,
    issue,
    local_client,
    login,
    shared_client,
    stream_result,
    wait_for_run,
    web,
)
from .openai_helpers import call as model_call
from .openai_helpers import message, response
from .queue.helpers import clear, complete, database
from .queue.test_recovery import expire
from .queue.test_resources import activate, actor
from .run_helpers import DATABASE, Bank, call, question, script, until, use
from .test_playground_websocket import connect, result, snapshot
from .test_task_progress import lookup, reader

QUEUE = "/runs/queue"
PREPARE = QUEUE + "/prepare"
SUBMIT = QUEUE + "/submit"
READ = {"message": "월요일 일정", "mode": "mock", "runtime": "7a", "agent_loop": "7c"}
UNKNOWN = {"state": "unknown_outcome"}


def request(message="월요일 일정", **options):
    return {
        "message": message,
        "mode": "mock",
        "request_id": str(uuid4()),
        "runtime": "7a",
        **options,
    }


def direct(body):
    return {k: value for k, value in body.items() if k != "runtime"}


def begin(client, body):
    reply = client.post(QUEUE, json=body)
    assert reply.status_code == 202
    view = reply.json()
    assert view["runtime"] == "7a"
    assert view.get("agent_loop") == body.get("agent_loop")
    return "/runs/" + view["run_id"]


def prepare_read(client, body=READ, **kwargs):
    issued = client.post(PREPARE, json=body, **kwargs).raise_for_status().json()
    assert set(issued) == {"request_id"} and UUID(issued["request_id"])
    return body | issued


def read_status(client, body, **kwargs):
    key = {"request_id": body["request_id"]}
    return client.post("/runs/status", json=key, **kwargs).raise_for_status().json()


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
            SELECT task_id, handler, request, state, outcome, result_id, entry_id, settled, released,
                   rt_task.user_id AS owner_id, rt_ticket.user_id AS worker_user_id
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
        assert row["outcome"] == "succeeded" and row["result_id"]
    assert len({row["result_id"] for row in rows}) == 1


def test_queue_requires_postgres_without_changing_the_default(monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with local_client() as client:
        config = client.get("/config").json()
        assert config["runtime_7a"] is False and config["runtime_read_receipts"] is False
        body = request()
        assert client.post(QUEUE, json=body).status_code == 503
        assert client.post(PREPARE, json=READ).status_code == 503
        assert not client.app_state["runs"]
        del body["runtime"]
        start = client.post("/runs", json=body)
        assert start.status_code == 202 and "runtime" not in start.json()
        view = wait_for_run(client, "/runs/" + start.json()["run_id"], "completed")
        assert "면접" in view["message"] and "runtime" not in view


def test_explicit_queue_selection_is_web_only(proxy, engine, monkeypatch):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    with shared_client(proxy) as client:
        auth = {"X-API-Key": issue(client)["api_key"]}
        public = client.get(SCHEMA_PATH).json()["paths"]
        config = client.get("/api/config", headers=auth).raise_for_status().json()
        assert "runtime_7a" not in config and "runtime_read_receipts" not in config
        for route in (QUEUE, PREPARE, SUBMIT):
            assert "/api" + route not in public
            body = READ if route == PREPARE else request(agent_loop="7c")
            assert client.post("/api" + route, headers=auth, json=body).status_code in {404, 405}
        assert client.post("/api/runs", headers=auth, json=request()).status_code == 422
        assert not client.app_state["runs"]


@pytest.mark.runtime_db
def test_prepared_read_binds_one_issued_key_to_the_original_web_input(postgres, monkeypatch):
    with local_client() as client:
        assert client.get("/config").json()["runtime_read_receipts"] is True
        previous = set(client.app_state["runs"])
        body = prepare_read(client)
        assert read_status(client, body) == UNKNOWN
        assert client.post(PREPARE, json=body).status_code == 422
        assert client.post(SUBMIT, json=READ).status_code == 422
        for path, valid in ((PREPARE, READ), (SUBMIT, body)):
            for change in (
                {"mode": "openai"},
                {"runtime": "direct"},
                {"agent_loop": "7c-tools"},
                {"previous_run_id": str(uuid4())},
                {"extra": "private-input"},
            ):
                response = client.post(path, json=valid | change)
                assert response.status_code == 422 and "private-input" not in response.text
        direct = {field: body[field] for field in ("message", "mode", "request_id")}
        for path, invalid in (
            ("/runs", direct),
            ("/runs/read", direct),
            (QUEUE, body),
            (SUBMIT, body | {"message": "화요일 일정"}),
            (SUBMIT, body | {"request_id": str(uuid4())}),
        ):
            assert client.post(path, json=invalid).status_code == 409
        assert set(client.app_state["runs"]) == previous and not turns(postgres)
        assert read_status(client, body) == UNKNOWN
        with monkeypatch.context() as full:
            full.setattr(
                queued_turn, "capacity", AsyncMock(side_effect=Rejected(429, "USER_LIMIT"))
            )
            assert client.post(SUBMIT, json=body).status_code == 429
            assert set(client.app_state["runs"]) == previous and not turns(postgres)
        view = client.post(SUBMIT, json=body).raise_for_status().json()
        assert client.post(QUEUE, json=body).status_code == 409
        wait_for_run(client, "/runs/" + view["run_id"], "completed", timeout=10)
    # 가상 조회의 실행과 제출 근거는 재기동으로 사라져도 일반 실행에 키를 재사용할 수 없다.
    with local_client() as client:
        assert read_status(client, body) == UNKNOWN
        assert client.post(SUBMIT, json=body).status_code == 409
        assert client.post(QUEUE, json=body).status_code == 409
        assert client.post("/runs", json=direct).status_code == 409
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_concurrent_read_submission_and_status_keep_the_public_run_after_answer(postgres):
    together = Barrier(2)
    with local_client() as client:
        previous = set(client.app_state["runs"])
        body = prepare_read(client, READ | {"message": "일정 알려줘"})
        issued = postgres.execute(
            "SELECT issued_at, expires_at FROM runtime.rt_receipt WHERE key_id=%s",
            (body["request_id"],),
        ).fetchone()
        assert issued and issued[0] < issued[1]

        def send():
            together.wait(timeout=10)
            response = client.post(SUBMIT, json=body)
            assert response.status_code == 202
            return response.json()

        with ThreadPoolExecutor(2) as pool:
            replies = [pool.submit(send) for _ in range(2)]
            first, retry = [job.result() for job in replies]
        run_id = first["run_id"]
        assert retry["run_id"] == run_id
        assert first["runtime"] == "7a" and first["agent_loop"] == "7c"
        path = "/runs/" + run_id
        question = wait_for_run(client, path, "waiting_clarification", timeout=10)["clarification"]
        accepted = {"state": "accepted", "run_id": run_id}
        assert read_status(client, body) == accepted
        choice = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
        answer = {"question_id": question["question_id"], "option_id": choice["id"]}
        assert client.post(path + "/answer", json=answer).status_code == 200
        final = wait_for_run(client, path, "completed", timeout=10)
        assert "팀 회의" in final["message"] and final["summary"]["tool_calls"] == 1
        assert read_status(client, body) == accepted
        assert client.post(SUBMIT, json=body).raise_for_status().json()["run_id"] == run_id
        assert set(client.app_state["runs"]) - previous == {UUID(run_id)}
        receipt = postgres.execute(
            """SELECT h.issued_at,h.expires_at,h.state,h.run_id,t.request->>'input_id',h.evidence_id
               FROM runtime.rt_receipt h JOIN runtime.rt_run r USING(run_id)
               JOIN runtime.rt_task t USING(task_id)
               WHERE h.key_id=%s AND t.source_key=h.key_id::text""",
            (body["request_id"],),
        ).fetchone()
        assert receipt[:3] == (*issued, "accepted") and receipt[3] != UUID(run_id)
        assert UUID(receipt[4]) == receipt[5]

        async def expire_receipt():
            async with client.app_state["storage"].store.conn.connection() as conn:
                await conn.execute(
                    "UPDATE runtime.rt_receipt SET expires_at=clock_timestamp() WHERE key_id=%s",
                    (body["request_id"],),
                )

        client.portal.call(expire_receipt)
        assert read_status(client, body) == UNKNOWN
        assert client.post(SUBMIT, json=body).status_code == 503
        assert client.get(path).json() == final
    assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
def test_read_receipt_requires_original_scope_and_login_key(postgres, proxy, engine, monkeypatch):
    origin = {"Origin": f"https://{HOST}"}
    with shared_client(proxy) as client:
        first, second = issue(client), issue(client)
        login(client, first)
        body = prepare_read(client, headers=origin)
        view = client.post(SUBMIT, json=body, headers=origin).raise_for_status().json()
        run_id = view["run_id"]
        path = "/runs/" + run_id
        final = wait_for_run(client, path, "completed", timeout=10)
        reserve, settle, record = AsyncMock(), AsyncMock(), Mock()
        monkeypatch.setattr(QuotaManager, "reserve", reserve)
        monkeypatch.setattr(QuotaManager, "settle", settle)
        monkeypatch.setattr(UsageLedger, "record", record)
        login(client, second)
        for headers in (origin, web("dev2")):
            assert read_status(client, body, headers=headers) == UNKNOWN
            assert client.post(SUBMIT, json=body, headers=headers).status_code == 409
        login(client, first)
        assert read_status(client, body, headers=origin) == {"state": "accepted", "run_id": run_id}
        # 같은 키로 인증해도 개발자 API는 웹 전용 영수증을 조회할 수 없다.
        with monkeypatch.context() as patch:
            lookup = AsyncMock()
            patch.setattr(client.app_state["storage"].turns.reads, "status", lookup)
            api = client.post(
                "/api/runs/status",
                json={"request_id": body["request_id"]},
                headers={"X-API-Key": first["api_key"]},
            )
            assert api.raise_for_status().json() == UNKNOWN
            lookup.assert_not_awaited()
            for error, code in (
                (Rejected(403, "FORBIDDEN"), 403),
                (Rejected(503, "LOOKUP_UNAVAILABLE"), 503),
                (TimeoutError(), 503),
            ):
                lookup.side_effect = error
                assert client.post(SUBMIT, json=body, headers=origin).status_code == code
        retry = client.post(SUBMIT, json=body, headers=origin)
        assert retry.status_code == 202 and retry.json() == final
        assert client.get(path).json()["summary"] == final["summary"]
        reserve.assert_not_called()
        settle.assert_not_called()
        record.assert_not_called()
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize("committed", [False, True])
def test_unconfirmed_read_looks_up_the_original_submission_without_resending(
    postgres, monkeypatch, committed
):
    submit = Intake.submit
    attempts = []
    read = AsyncMock(wraps=demo.read_schedule)

    async def lose_reply(self, scope, request_id, request):
        attempts.append(request_id)
        if committed:
            await submit(self, scope, request_id, request)
        raise Rejected(503, "SUBMIT_UNCONFIRMED")

    monkeypatch.setattr(Intake, "submit", lose_reply)
    monkeypatch.setattr(demo, "read_schedule", read)
    with local_client() as client:
        body = prepare_read(client)
        response = client.post(SUBMIT, json=body)
        if committed:
            assert response.status_code == 202
            run_id = response.json()["run_id"]
            assert read_status(client, body) == {"state": "accepted", "run_id": run_id}
            wait_for_run(client, "/runs/" + run_id, "completed", timeout=10)
            assert client.post(SUBMIT, json=body).raise_for_status().json()["run_id"] == run_id
        else:
            assert response.status_code == 503 and read_status(client, body) == UNKNOWN
            original = set(client.app_state["runs"])
            assert client.post(SUBMIT, json=body).status_code == 503
            assert read_status(client, body) == UNKNOWN
            assert set(client.app_state["runs"]) <= original
    assert attempts == [UUID(body["request_id"])]
    assert read.await_count == int(committed)
    if committed:
        assert_completed_turns(postgres, body, 1)
    else:
        assert not turns(postgres)


@pytest.mark.runtime_db
def test_lost_read_commit_and_lookup_recover_only_the_original_failed_run(postgres, monkeypatch):
    submit = Intake.submit
    read = AsyncMock(wraps=demo.read_schedule)

    async def lose_reply(self, scope, request_id, request):
        await submit(self, scope, request_id, request)
        raise Rejected(503, "SUBMIT_UNCONFIRMED")

    monkeypatch.setattr(demo, "read_schedule", read)
    with local_client() as client:
        body = prepare_read(client)
        with monkeypatch.context() as loss:
            loss.setattr(Intake, "submit", lose_reply)
            loss.setattr(
                Intake, "request_status", AsyncMock(side_effect=Rejected(503, "LOOKUP_UNAVAILABLE"))
            )
            assert client.post(SUBMIT, json=body).status_code == 503
            assert read_status(client, body) == UNKNOWN
        status = read_status(client, body)
        assert status["state"] == "accepted"
        path = "/runs/" + status["run_id"]
        wait_for_run(client, path, "failed", timeout=10)
        assert read_status(client, body) == status
        assert client.post(SUBMIT, json=body).status_code == 503
    assert len(turns(postgres)) == 1
    read.assert_not_awaited()


@pytest.mark.runtime_db
def test_unsubmitted_read_receipts_are_erased_by_owner_and_expiry(postgres, reopen, proxy):
    with shared_client(proxy) as client:
        removed = prepare_read(client, headers=web())
        expired = prepare_read(client, headers=web("dev2"))
        kept = prepare_read(client, headers=web("dev2"))

    async def prune():
        async with reopen() as storage:
            async with storage.store.conn.connection() as conn, conn.transaction():
                assert await erase_turns(conn, scope_for("basic", "dev1"))
                await conn.execute(
                    """UPDATE runtime.rt_receipt SET issued_at=clock_timestamp()-interval '2 hours',
                       expires_at=clock_timestamp()-interval '1 minute' WHERE key_id=%s""",
                    (expired["request_id"],),
                )
            await _Jobs(storage.store.conn, Registry()).prune_turns()

    asyncio.run(prune())
    keys = {str(row[0]) for row in postgres.execute("SELECT key_id FROM runtime.rt_receipt")}
    assert keys == {kept["request_id"]} and removed["request_id"] not in keys
    assert not turns(postgres)


@pytest.mark.runtime_db
def test_queue_rejects_invalid_options_before_registration(postgres, gateway_api, budget_path):
    with local_client() as client:
        body = request()
        for field in ("message", "mode", "request_id", "runtime"):
            incomplete = body.copy()
            del incomplete[field]
            error = client.post(QUEUE, json=incomplete)
            assert error.status_code == 422 and body["message"] not in error.text
        error = client.post(QUEUE, json=body | {"message": "긴 입력" * 1200})
        assert error.status_code == 422 and "긴 입력" not in error.text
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


def delay_settlement_until_shutdown(monkeypatch):
    # 대기 카드나 최종 답이 먼저 보이고 서버 종료가 정산보다 앞서는 순서를 만든다.
    settle = JobQueue.settle
    settling = Event()
    stopping = Event()
    suspend = runs.Run.suspend

    async def delayed(self, ticket, result):
        settling.set()
        async with asyncio.timeout(5):
            while not stopping.is_set():
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        return await settle(self, ticket, result)

    async def signal_stop(self):
        stopping.set()
        await suspend(self)

    monkeypatch.setattr(JobQueue, "settle", delayed)
    monkeypatch.setattr(runs.Run, "suspend", signal_stop)
    return settling


@pytest.mark.runtime_db
def test_shutdown_after_completion_keeps_worker_result(postgres, monkeypatch):
    settling = delay_settlement_until_shutdown(monkeypatch)
    body = request()
    with local_client() as client:
        path = begin(client, body)
        final = wait_for_run(client, path, "completed", timeout=10)
        assert settling.wait(5)
    assert_completed_turns(postgres, body, 1)
    assert turns(postgres)[0]["result_id"] == UUID(final["run_id"])


@pytest.mark.runtime_db
def test_queue_preserves_pending_approval_over_restart(postgres, monkeypatch):
    bank = Bank()
    use(monkeypatch, script([call(amount=3)], "처리 완료"), bank.spec())
    body = request("가상 이체")
    settling = delay_settlement_until_shutdown(monkeypatch)
    with local_client() as client:
        path = begin(client, body)
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        assert settling.wait(5)
    assert turns(postgres)[0]["result_id"] == UUID(path.split("/")[-1])
    assert not bank.sent
    assert_completed_turns(postgres, body, 1)

    with local_client() as client:
        pending = wait_for_run(client, path, "waiting_approval")
        assert pending["runtime"] == "7a" and pending["approval"] == approval
        assert begin(client, body) == path and not bank.sent
        decision = {"approval_id": approval["approval_id"], "approve": True}

        async def full(*args, **kwargs):
            raise Rejected(503, "QUEUE_FULL")

        with monkeypatch.context() as patch:
            patch.setattr(queued_turn, "capacity", full)
            assert client.post(path + "/decision", json=decision).status_code == 429
            assert client.get(path).json()["approval"] == approval
            assert not bank.sent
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
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        assert started.wait(5)
        assert (
            client.post("/runs", json={"message": "월요일 일정", "mode": "mock"}).status_code == 429
        )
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
    monkeypatch.delenv(ANDROID_7B, raising=False)
    monkeypatch.delenv(ANDROID_7C_ALL, raising=False)
    monkeypatch.delenv(ANDROID_7C, raising=False)
    monkeypatch.delenv(ANDROID_ALL, raising=False)
    monkeypatch.delenv(ANDROID_USER, raising=False)
    monkeypatch.delenv("HEARTS_ANDROID_GATEWAY_USER_ID", raising=False)
    monkeypatch.delenv("HEARTS_ANDROID_GATEWAY_POLICY", raising=False)
    return api


ANDROID = {"X-Hearts-Platform": "android"}
ANDROID_ALL = "HEARTS_ANDROID_7A_ALL"
ANDROID_7B = "HEARTS_ANDROID_7B_USER_ID"
ANDROID_SOCKET = f"wss://{HOST}/api/runs/ws"
ANDROID_7C_ALL = "HEARTS_ANDROID_7C_ALL"
ANDROID_7C = "HEARTS_ANDROID_7C_USER_ID"
ANDROID_USER = "HEARTS_ANDROID_7A_USER_ID"


def android_gateway(monkeypatch, policy, user="dev1"):
    monkeypatch.setenv("HEARTS_ANDROID_GATEWAY_USER_ID", str(scope_for("api", user).user_id))
    monkeypatch.setenv("HEARTS_ANDROID_GATEWAY_POLICY", policy)


def android_auto(monkeypatch, all_users):
    if all_users:
        monkeypatch.setenv(ANDROID_ALL, "1")
    else:
        monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
        android_gateway(monkeypatch, "auto")


def android_request(**extra):
    return {"message": "가상 도서관 이용 시간", "request_id": str(uuid4()), **extra}


@pytest.mark.parametrize("target", ["", "*", "invalid", str(scope_for("session", "dev1").user_id)])
def test_android_socket_requires_an_explicit_api_owner(
    proxy, engine, monkeypatch, gateway_api, target
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, target)
    with shared_client(proxy) as client:
        headers = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        assert (
            "android_7b" not in client.get("/api/config", headers=headers).raise_for_status().json()
        )
        with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET, headers):
            pytest.fail("지정하지 않은 계정이 연결됐습니다.")


def test_android_socket_rejects_other_accounts_platforms_and_command_negotiation(
    proxy, engine, monkeypatch, gateway_api
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        assert client.get("/api/config", headers=auth).json()["android_7b"] is True
        for headers in (other, key, key | {"X-Hearts-Platform": "ios"}):
            assert (
                "android_7b"
                not in client.get("/api/config", headers=headers).raise_for_status().json()
            )
        for headers in (
            other,
            key,
            ANDROID,
            key | {"X-Hearts-Platform": "ios"},
            auth | {"X-Hearts-Proxy-Key": "invalid"},
            auth | {"Origin": f"https://{HOST}"},
            auth | {"X-Mobile-Token": "invalid"},
            auth | {"Cookie": "unused=1"},
        ):
            with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET, headers):
                pytest.fail("허용되지 않은 Android 구독입니다.")
        with pytest.raises(WebSocketDisconnect), connect(client, ANDROID_SOCKET + "?q=1", auth):
            pytest.fail("질의 문자열을 허용했습니다.")
        for features in (["playground.commands"], ["playground.commands", "playground.details"]):
            with connect(client, ANDROID_SOCKET, auth) as socket:
                hello = socket.receive_json()
                assert (
                    hello["features"] == ["android.timeline"] and not hello["feature_negotiation"]
                )
                socket.send_json({"type": "client.features", "features": features})
                assert socket.receive_json()["code"] == "subscription_unavailable"
                assert socket.receive()["type"] == "websocket.close"


def expect_android_command_rejection(socket, ids, question):
    # 질문 공개 후 7a 턴 정산이 끝나면 같은 질문 알림이 거절 응답보다 먼저 올 수 있다.
    # applied 전의 미확인 한도 안에서 같은 구독·질문의 순차 알림만 허용한다.
    frame = socket.receive_json()
    for seq in range(1, WINDOW + 1):
        if frame["type"] != "event":
            break
        assert frame == {
            "type": "event",
            **ids,
            "seq": seq,
            "revision": seq + 1,
            "kind": "clarification",
            "data": {
                "question_id": question["question_id"],
                "expires_at": datetime.fromisoformat(question["expires_at"]).isoformat(),
            },
        }
        frame = socket.receive_json()
    assert frame == {"type": "error", "code": "subscription_unavailable", "retryable": False}
    assert socket.receive()["type"] == "websocket.close"


@pytest.mark.runtime_db
def test_android_subscription_only_observes_original_key_and_resumes_same_run(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    sent, replies = gateway_api
    replies.extend(
        [
            response(
                model_call("ask_user", question="어느 요일인가요?", options=[]), model=LUNA_MODEL_ID
            ),
            response(message("정상 운영합니다."), model=LUNA_MODEL_ID),
        ]
    )
    body = android_request()
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        second = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        run_id = start["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth, timeout=10)
        assert waiting["decision_policy"] == "7c" and waiting["llm_gateway"] == "auto"
        for headers in (second, other):
            assert client.get(path + "/timeline", headers=headers).status_code == 404

        def subscribe_app(socket):
            assert socket.accepted_subprotocol == "hearts.v1"
            assert socket.receive_json()["features"] == ["android.timeline"]
            ids = {"run_id": run_id, "sub_id": str(uuid4())}
            socket.send_json({"type": "subscribe", **ids})
            return ids, socket.receive_json()

        with connect(client, ANDROID_SOCKET, second) as socket:
            assert subscribe_app(socket)[1]["code"] == "subscription_unavailable"
        with connect(client, ANDROID_SOCKET, auth) as socket:
            ids, sync = subscribe_app(socket)
            assert sync["view"] == {"status": "waiting_clarification"}
            assert "timeline" not in sync
            # 대기 상태를 다시 알리는 시점과 읽기 전용 연결의 명령 거절을 겹치게 한다.
            client.portal.call(client.app_state["runs"][UUID(run_id)].changed.set)
            socket.send_json(
                {
                    "type": "command",
                    **ids,
                    "command_id": str(uuid4()),
                    "expected_revision": 1,
                    "action": "cancel",
                    "data": {},
                }
            )
            expect_android_command_rejection(socket, ids, waiting["clarification"])
        assert len(sent) == 1
        assert client.get(path, headers=auth).raise_for_status().json() == waiting
        with connect(client, ANDROID_SOCKET, auth) as socket:
            ids, sync = subscribe_app(socket)
            assert sync["type"] == "sync" and ids.items() <= sync.items()
            page = client.get(path + "/timeline?after=0", headers=auth).raise_for_status().json()
            assert page["view"] == waiting and page["through"] > 0
            socket.send_json({"type": "applied", **ids, "seq": 0})
            answer = {"question_id": waiting["clarification"]["question_id"], "text": "화요일"}
            assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
            result(socket, ids, "completed")
        end = client.get(path + "/timeline", params={"after": page["through"]}, headers=auth).json()
        sse = client.get(path + "/events", headers=auth | {"Last-Event-ID": str(page["through"])})
        assert stream_result(sse.text) == end["view"]
        assert end["view"]["run_id"] == run_id and end["view"]["status"] == "completed"
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == run_id
        monkeypatch.setattr("app.websocket_v1.playground.RECHECK", 0.1)
        with connect(client, ANDROID_SOCKET, auth) as socket:
            assert subscribe_app(socket)[1]["view"]["status"] == "completed"
            expire_keys(engine, keys.c.digest == digest(auth["X-API-Key"]))
            assert socket.receive()["type"] == "websocket.close"
        assert client.get(path + "/timeline", headers=auth).status_code == 401
    assert len(sent) == 2
    assert_completed_turns(postgres, body, 2)


@pytest.mark.parametrize(
    "target", [None, "", "*", "not-a-uuid", str(scope_for("session", "dev1").user_id)]
)
def test_android_queue_is_off_unless_the_authenticated_user_matches(
    proxy, engine, monkeypatch, target, gateway_api, budget_path
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    android_gateway(monkeypatch, "auto")
    if target is None:
        monkeypatch.delenv(ANDROID_USER, raising=False)
    else:
        monkeypatch.setenv(ANDROID_USER, target)
    gateway_api[1].append(response(message("월요일은 쉽니다.")))
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        reply = client.post("/api/runs", headers=auth, json=android_request())
        assert reply.status_code == 202 and "runtime" not in reply.json()
        assert "llm_gateway" not in reply.json() and "decision_policy" not in reply.json()
        path = "/api/runs/" + reply.json()["run_id"]
        wait_for_run(client, path, "completed", headers=auth)


@pytest.mark.parametrize("all_users", [False, True])
def test_android_queue_filters_the_client_before_requiring_postgres(
    proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    android_auto(monkeypatch, all_users)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    sent, replies = gateway_api
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        body = android_request()
        assert client.post("/api/runs", headers=ANDROID, json=body).status_code == 401
        assert client.post("/api/runs", headers=auth, json=body).status_code == 503
        # 위치 사용과 지도 표시는 독립적인 선택 필드다. DB가 없으면 직접 실행하지 않는다.
        for options in ({"location": True}, {"location": False, "can_show_map": False}):
            assert client.post("/api/runs", headers=auth, json=body | options).status_code == 503
        assert (
            client.post(
                "/api/runs", headers=auth, json=body | {"files": [str(uuid4())]}
            ).status_code
            == 404
        )
        for field, value in (
            ("runtime", "7a"),
            ("agent_loop", "7c"),
            ("llm_gateway", "luna"),
            ("decision_policy", "7c"),
            ("decision_7c", True),
            ("can_show_map", "true"),
            ("location", 1),
        ):
            assert (
                client.post("/api/runs", headers=auth, json=body | {field: value}).status_code
                == 422
            )
        token = auth | {"X-Mobile-Token": "invalid"}
        assert client.post("/api/runs", headers=token, json=body).status_code == 422
        assert not client.app_state["runs"] and not sent
        for headers, change in (
            (key, {}),
            (key | {"X-Hearts-Platform": "ios"}, {}),
            ([*auth.items(), ("X-Hearts-Platform", "ios")], {}),
            ([*auth.items(), *ANDROID.items()], {}),
            (auth, {"mode": "openai"}),
            (auth, {"request_id": None}),
            (auth, {"voice": False}),
            (auth, {"can_show_map": True, "mode": "openai"}),
            (auth, {"can_show_map": True, "location": True, "voice": False}),
            (key | {"X-Hearts-Platform": "ios"}, {"can_show_map": True}),
        ):
            replies.append(response(message("정상 응답")))
            reply = client.post("/api/runs", headers=headers, json=android_request(**change))
            assert reply.status_code == 202 and "runtime" not in reply.json()
            assert "llm_gateway" not in reply.json()
            assert "decision_policy" not in reply.json()
            path = "/api/runs/" + reply.json()["run_id"]
            wait_for_run(client, path, "completed", headers=key)


@pytest.mark.parametrize("flag", ["0", "true", "*"])
def test_android_all_requires_explicit_opt_in(
    proxy, engine, monkeypatch, gateway_api, budget_path, flag
):
    monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
    monkeypatch.setenv(ANDROID_ALL, flag)
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "auto")
    gateway_api[1].append(response(message("정상 응답")))
    with shared_client(proxy) as client:
        target = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        assert client.post("/api/runs", headers=target, json=android_request()).status_code == 503
        reply = client.post("/api/runs", headers=other, json=android_request())
        assert reply.status_code == 202
        assert "runtime" not in reply.json() and "llm_gateway" not in reply.json()
        wait_for_run(client, "/api/runs/" + reply.json()["run_id"], "completed", headers=other)


@pytest.mark.runtime_db
@pytest.mark.parametrize("location", [False, True])
def test_android_map_chat_keeps_queue_and_location_permission(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, location
):
    android_auto(monkeypatch, True)
    monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
    monkeypatch.setenv("KAKAO_REST_API_KEY", "offline-test")
    sent, replies = gateway_api
    answer = "지도에 표시했습니다." if location else "현재 위치 사용을 허용해 주세요."
    replies.extend(
        [
            response(model_call("show_current_location"), model=LUNA_MODEL_ID),
            response(message(answer), model=LUNA_MODEL_ID),
        ]
    )
    body = android_request(message="지금 내 위치를 지도에 보여 줘", can_show_map=True)
    if location:
        body["location"] = True
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert start.get("runtime") == "7a" and start.get("decision_policy") == "7c"
        path = "/api/runs/" + start["run_id"]
        if location:
            run = client.app_state["runs"][UUID(start["run_id"])]
            client.portal.call(until, lambda: run.location_request)
            timeline = client.get(path + "/timeline", headers=auth).raise_for_status().json()
            request_id = timeline["view"]["location_request"]["request_id"]
            point = {"request_id": request_id, "latitude": 37.123456, "longitude": 127.654321}
            assert client.post(path + "/location", headers=auth, json=point).status_code == 204
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        events = client.get(path + "/events", headers=auth).text
        retry = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        for view in (final, stream_result(events), retry):
            assert view["run_id"] == start["run_id"]
            assert view["runtime"] == "7a" and view["decision_policy"] == "7c"
            assert view["llm_gateway"] == "auto" and "agent_loop" not in view
            assert ("nearby_map" in view) == location
        assert events.count("event: location_request\n") == int(location)
        assert final["summary"]["tool_calls"] == 1 and len(sent) == 2
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("all_decisions", "options"),
    [(False, {}), (True, {}), (False, {"can_show_map": True})],
)
def test_android_7c_read_decisions_follow_owner_or_all_users(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, run_logs, all_decisions, options
):
    android_auto(monkeypatch, True)
    if all_decisions:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([reader(lookup)], []))
    sent, replies = gateway_api
    body = android_request(**options)
    with shared_client(proxy) as client:
        for owner in ("dev1", "dev2"):
            enabled = all_decisions or owner == "dev1"
            expected = 1 if enabled else 2
            headers = ANDROID | {"X-API-Key": issue(client, owner)["api_key"]}
            for i in (1, 2):
                item = model_call("lookup") | {"call_id": f"call_{i}", "id": f"fc_{i}"}
                replies.append(response(item, model=LUNA_MODEL_ID))
            final_model = LUNA_MODEL_ID if expected == 1 else OPENAI_MODEL_ID
            replies.append(response(message("확인했습니다."), model=final_model))
            start = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            path = "/api/runs/" + start["run_id"]
            final = wait_for_run(client, path, "completed", headers=headers, timeout=10)
            retry = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            for view in (
                start,
                final,
                retry,
                stream_result(client.get(path + "/events", headers=headers).text),
            ):
                assert view["run_id"] == start["run_id"]
                assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
                assert "agent_loop" not in view
                assert view.get("decision_policy") == ("7c" if enabled else None)
            assert final["summary"]["tool_calls"] == expected
            decisions = [
                r["status"]
                for r in run_logs()
                if r["run_id"] == start["run_id"] and r["stage"] == "decision_7c"
            ]
            assert decisions == (["completed", "stopped"] if enabled else [])
    assert len(sent) == 6
    rows = turns(postgres)
    assert len(rows) == 2 and len({r["owner_id"] for r in rows}) == 2
    assert all(r["settled"] and r["released"] and r["outcome"] == "succeeded" for r in rows)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("queue_all", "decision_flag", "owner"),
    [
        (True, "0", ""),
        (True, "true", ""),
        (True, " 1", ""),
        (True, "*", ""),
        (False, "1", ""),
        (True, "0", "*"),
        (True, "0", "invalid"),
        (True, "0", str(scope_for("session", "dev1").user_id)),
    ],
)
def test_7c_invalid_selector_cannot_broaden_scope(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, queue_all, decision_flag, owner
):
    android_auto(monkeypatch, queue_all)
    monkeypatch.setenv(ANDROID_7C_ALL, decision_flag)
    monkeypatch.setenv(ANDROID_7C, owner)
    gateway_api[1].append(response(message("기존 답변"), model=LUNA_MODEL_ID))
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        final = wait_for_run(
            client, "/api/runs/" + start["run_id"], "completed", headers=auth, timeout=10
        )
        assert final["runtime"] == "7a" and final["llm_gateway"] == "auto"
        assert "decision_policy" not in start and "decision_policy" not in final


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_decisions", [False, True])
def test_android_all_routes_both_owners_and_keeps_same_request_id_separate(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_decisions
):
    monkeypatch.setenv(ANDROID_ALL, "1")
    if all_decisions:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    # 기존 한 계정의 고정 정책이 전체 적용에 섞이지 않아야 한다.
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "terra")
    sent, replies = gateway_api
    expected = {}
    body = android_request()
    with shared_client(proxy) as client:
        first = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        second = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        for user, auth, other, prompt, role, model in (
            ("dev1", first, second, "오늘 저녁 메뉴 추천해 줘", "chat", LUNA_MODEL_ID),
            ("dev2", second, first, "두 메뉴의 장단점을 심층 분석해 줘", "reason", OPENAI_MODEL_ID),
        ):
            replies.append(response(message("답변입니다."), model=model))
            request_body = body | {"message": prompt}
            start = client.post("/api/runs", headers=auth, json=request_body)
            assert start.status_code == 202
            run_id = start.json()["run_id"]
            path = "/api/runs/" + run_id
            final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
            for view in (start.json(), final):
                assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
                if all_decisions:
                    assert view["decision_policy"] == "7c"
                else:
                    assert "decision_policy" not in view
            roles = final["summary"]["bedrock"]["roles"]
            assert [(r["role"], r["model_id"]) for r in roles] == [(role, model)]
            assert client.get(path, headers=other).status_code == 404
            assert client.get(path + "/events", headers=other).status_code == 404
            assert client.post(path + "/cancel", headers=other).status_code == 404
            retry = client.post("/api/runs", headers=auth, json=request_body)
            assert retry.json()["run_id"] == run_id
            expected[UUID(run_id)] = str(scope_for("api", user).user_id)
        for auth in (first, second):
            assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID, OPENAI_MODEL_ID]
    rows = turns(postgres)
    assert len(rows) == len(expected) == 2
    assert {r["result_id"] for r in rows} == expected.keys()
    for row in rows:
        assert row["owner_id"] == row["worker_user_id"] == expected[row["result_id"]]
        assert row["handler"] == "playground.turn@1" and row["outcome"] == "succeeded"
        assert row["entry_id"] and row["settled"] and row["released"]


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("initial", "later", "options"),
    [
        ("", None, {}),
        ("luna", None, {}),
        ("", "luna", {}),
        ("luna", "", {}),
        ("luna", "terra", {}),
        ("", "auto", {}),
        # 앞 대화가 만료돼도 지도 옵션과 이전 실행 ID는 원래 턴에서 복원한다.
        pytest.param(
            "luna",
            "auto",
            {"previous_run_id": str(UUID(int=1)), "can_show_map": True, "location": True},
            id="map-follow-up",
        ),
    ],
)
def test_android_queue_reuses_the_original_run_and_sse_after_config_change(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, initial, later, options
):
    sent, replies = gateway_api
    android_gateway(monkeypatch, initial)
    if initial == "luna":
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    policy = "7c" if initial == "luna" else None
    model = LUNA_MODEL_ID if initial == "luna" else OPENAI_MODEL_ID
    replies.extend(
        [
            response(model_call("ask_user", question="어느 요일인가요?", options=[]), model=model),
            response(message("화요일은 정상 운영합니다."), model=model),
        ]
    )
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    body = android_request(**options)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        reply = client.post("/api/runs", headers=auth, json=body)
        assert reply.status_code == 202 and reply.json()["runtime"] == "7a"
        run_id = reply.json()["run_id"]
        path = "/api/runs/" + run_id
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth, timeout=10)
        assert waiting.get("llm_gateway") == (initial or None)
        assert waiting.get("decision_policy") == policy
        assert client.get(path, headers=other).status_code == 404
        assert client.post(path + "/cancel", headers=other).status_code == 404
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == run_id
        changed = body | {"previous_run_id": str(uuid4())}
        assert client.post("/api/runs", headers=auth, json=changed).status_code == 409
    assert_completed_turns(postgres, body, 1)
    assert len(sent) == 1

    if later == "auto":
        monkeypatch.setenv(ANDROID_ALL, "1")
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    else:
        monkeypatch.setenv(ANDROID_7C, "" if policy else str(scope_for("api", "dev1").user_id))
    if later is None:
        monkeypatch.delenv(ANDROID_USER)
    else:
        android_gateway(monkeypatch, later)
    with shared_client(proxy) as client:
        with monkeypatch.context() as patch:
            patch.delenv("OPENAI_API_KEY")
            resumed = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert resumed["run_id"] == run_id and resumed["runtime"] == "7a"
        assert resumed.get("llm_gateway") == (initial or None)
        assert resumed.get("decision_policy") == policy
        assert resumed["clarification"] == waiting["clarification"]
        restored = client.app_state["runs"][UUID(run_id)]
        assert restored.can_show_map == body.get("can_show_map", False)
        assert restored.location == body.get("location", False)
        assert client.post("/api/runs", headers=auth, json=changed).status_code == 409
        answer = {"question_id": waiting["clarification"]["question_id"], "text": "화요일"}
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 409
        final = stream_result(client.get(path + "/events", headers=auth).text)
        assert final["run_id"] == run_id and final["runtime"] == "7a"
        assert final.get("llm_gateway") == (initial or None)
        assert final.get("decision_policy") == policy
        assert final["status"] == "completed" and final["message"] == "화요일은 정상 운영합니다."
        if later is None:
            replies.append(response(message("새 일반 채팅")))
            regular = client.post("/api/runs", headers=auth, json=android_request()).json()
            assert "runtime" not in regular and "llm_gateway" not in regular
            wait_for_run(client, "/api/runs/" + regular["run_id"], "completed", headers=auth)
    assert [r["model"] for r in sent] == [model, model] + (
        [OPENAI_MODEL_ID] if later is None else []
    )
    assert_completed_turns(postgres, body, 2)
    assert all(row["result_id"] == UUID(run_id) for row in turns(postgres))


@pytest.mark.runtime_db
def test_android_rollback_keeps_both_original_waits_and_routes_new_requests(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    replies.extend(
        [
            response(model_call("ask_user", question="어느 요일인가요?", options=[])),
            response(model_call("pay", amount=3)),
            response(message("화요일입니다.")),
            response(message("처리 완료")),
            response(message("새 요청")),
        ]
    )
    original, queued = android_request(), android_request(message="가상 이체")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        first = client.post("/api/runs", headers=auth, json=original).raise_for_status().json()
        first_path = "/api/runs/" + first["run_id"]
        question = wait_for_run(client, first_path, "waiting_clarification", headers=auth)
        assert "runtime" not in question

    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        second = client.post("/api/runs", headers=auth, json=queued).raise_for_status().json()
        second_path = "/api/runs/" + second["run_id"]
        approval = wait_for_run(client, second_path, "waiting_approval", headers=auth, timeout=10)
        assert approval["runtime"] == "7a" and not bank.sent

    monkeypatch.delenv(ANDROID_USER)
    with shared_client(proxy) as client:
        for body, waiting, field in (
            (original, question, "clarification"),
            (queued, approval, "approval"),
        ):
            retry = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
            assert retry["run_id"] == waiting["run_id"] and retry[field] == waiting[field]
            assert retry.get("runtime") == waiting.get("runtime")
        answer = {"question_id": question["clarification"]["question_id"], "text": "화요일"}
        assert client.post(first_path + "/answer", headers=auth, json=answer).status_code == 200
        assert "runtime" not in wait_for_run(client, first_path, "completed", headers=auth)
        decision = {"approval_id": approval["approval"]["approval_id"], "approve": True}
        assert (
            client.post(second_path + "/decision", headers=auth, json=decision).status_code == 200
        )
        final = wait_for_run(client, second_path, "completed", headers=auth, timeout=10)
        assert final["runtime"] == "7a" and len(bank.sent) == 1
        new = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        assert "runtime" not in new
        wait_for_run(client, "/api/runs/" + new["run_id"], "completed", headers=auth)
    assert len(sent) == 5 and len(bank.sent) == 1
    assert_completed_turns(postgres, queued, 2)
    assert {row["result_id"] for row in turns(postgres)} == {UUID(second["run_id"])}


@pytest.mark.runtime_db
def test_enabling_android_queue_does_not_move_a_restored_direct_followup(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    replies.extend(
        [
            response(message("평일에 이용할 수 있습니다.")),
            response(model_call("ask_user", question="어느 요일인가요?", options=[])),
            response(message("월요일에 방문하세요.")),
        ]
    )
    monkeypatch.delenv(ANDROID_USER, raising=False)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        first = (
            client.post("/api/runs", headers=auth, json=android_request()).raise_for_status().json()
        )
        wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=auth)
        body = android_request(message="언제 갈까요?", previous_run_id=first["run_id"])
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        waiting = wait_for_run(client, path, "waiting_clarification", headers=auth)
        assert "runtime" not in waiting

    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "luna")
    with shared_client(proxy) as client:
        retry = client.post("/api/runs", headers=auth, json=body)
        assert retry.status_code == 202 and retry.json()["run_id"] == start["run_id"]
        assert (
            "runtime" not in retry.json()
            and "llm_gateway" not in retry.json()
            and retry.json()["clarification"] == waiting["clarification"]
        )
        answer = {"question_id": waiting["clarification"]["question_id"], "text": "월요일"}
        assert client.post(path + "/answer", headers=auth, json=answer).status_code == 200
        final = wait_for_run(client, path, "completed", headers=auth)
        assert final["message"] == "월요일에 방문하세요." and "runtime" not in final
    assert len(sent) == 3
    assert not has_queue(postgres) or not turns(postgres)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("policy", "owner", "expected", "model"),
    [
        ("", "dev1", None, OPENAI_MODEL_ID),
        ("auto", "dev2", None, OPENAI_MODEL_ID),
        ("hybrid", "dev1", None, OPENAI_MODEL_ID),
        ("auto", "dev1", "auto", LUNA_MODEL_ID),
        ("luna", "dev1", "luna", LUNA_MODEL_ID),
        ("terra", "dev1", "terra", OPENAI_MODEL_ID),
    ],
)
def test_android_queue_preserves_context_model_and_usage_when_changing_platform(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, policy, owner, expected, model
):
    sent, replies = gateway_api
    android_gateway(monkeypatch, policy, owner)
    monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    replies.extend(
        [
            response(message("가상 도서관은 월요일에 쉽니다.")),
            response(message("화요일입니다."), model=model),
        ]
    )
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    with shared_client(proxy) as client:
        key = {"X-API-Key": issue(client)["api_key"]}
        auth = key | ANDROID
        first = (
            client.post("/api/runs", headers=key, json=android_request()).raise_for_status().json()
        )
        assert "runtime" not in first and "llm_gateway" not in first
        detail = wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=key)
        assert "decision_policy" not in first
        body = android_request(message="다음 날은요?", previous_run_id=first["run_id"])

        async def full(*args, **kwargs):
            raise Rejected(503, "QUEUE_FULL")

        with monkeypatch.context() as patch:
            patch.setattr(queued_turn, "capacity", full)
            assert client.post("/api/runs", headers=auth, json=body).status_code == 429
            assert len(sent) == 1 and not turns(postgres)
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        assert start["runtime"] == "7a" and start.get("llm_gateway") == expected
        assert start["decision_policy"] == "7c"
        path = "/api/runs/" + start["run_id"]
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        assert final["runtime"] == "7a" and "agent_loop" not in final
        assert final.get("llm_gateway") == expected
        assert final["decision_policy"] == "7c"
        if expected is None:
            assert "llm_gateway" not in final
        role = "chat" if expected == "auto" else "agent"
        usage = final["summary"]["bedrock"]
        assert [(r["role"], r["model_id"]) for r in usage["roles"]] == [(role, model)]
        assert client.post("/api/runs", headers=auth, json=body).json()["run_id"] == final["run_id"]
        assert client.post("/api/runs", headers=key, json=body).status_code == 409
        another_key = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        assert client.post("/api/runs", headers=another_key, json=body).status_code == 409
        assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 2
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, model]
    assert detail["message"] in json.dumps(sent[1]["input"], ensure_ascii=False)
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_users", [False, True])
def test_android_auto_matches_server_default_and_concurrent_retry_only_runs_once(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "auto")
    if all_users:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    else:
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    android_auto(monkeypatch, all_users)
    sent, replies = gateway_api
    replies.append(response(message("정상 응답"), model=LUNA_MODEL_ID))
    body = android_request()
    # 두 접수가 모두 최초 중복 검사를 지난 뒤 같은 요청을 한 번만 등록해야 한다.
    prepared = asyncio.Barrier(2)
    prepare = queued_turn.TurnQueue.prepare

    async def prepare_together(queue, scope):
        await prepare(queue, scope)
        await asyncio.wait_for(prepared.wait(), timeout=10)

    monkeypatch.setattr(queued_turn.TurnQueue, "prepare", prepare_together)
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        with ThreadPoolExecutor(2) as pool:
            submissions = [
                pool.submit(client.post, "/api/runs", headers=auth, json=body) for _ in range(2)
            ]
            first, retry = [job.result().raise_for_status().json() for job in submissions]
        assert first["run_id"] == retry["run_id"]
        for view in (first, retry):
            assert view["decision_policy"] == "7c"
            assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
        wait_for_run(client, "/api/runs/" + first["run_id"], "completed", headers=auth, timeout=10)
        assert client.get("/api/runs/usage", headers=auth).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_android_auto_requires_valid_settings_and_routes_reasoning_only_for_target(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path
):
    sent, replies = gateway_api
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "luna")
    monkeypatch.setenv(ANDROID_USER, str(scope_for("api", "dev1").user_id))
    android_gateway(monkeypatch, "auto")
    body = android_request(message="두 정책의 장단점을 심층 분석해 줘")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
        with monkeypatch.context() as patch:
            patch.setenv("HEARTS_LLM_MODELS", '{"reason":"luna"}')
            assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        with monkeypatch.context() as patch:
            patch.delenv("OPENAI_API_KEY")
            assert client.post("/api/runs", headers=auth, json=body).status_code == 422
        assert not sent and not client.app_state["runs"] and not turns(postgres)
        for headers, model, role in [
            (auth, OPENAI_MODEL_ID, "reason"),
            (other, LUNA_MODEL_ID, "agent"),
        ]:
            replies.append(response(message("분석 결과"), model=model))
            view = client.post("/api/runs", headers=headers, json=body).raise_for_status().json()
            assert view.get("runtime") == ("7a" if headers == auth else None)
            assert view.get("llm_gateway") == ("auto" if headers == auth else None)
            path = "/api/runs/" + view["run_id"]
            result = wait_for_run(client, path, "completed", headers=headers, timeout=10)
            assert result["summary"]["bedrock"]["roles"][0]["role"] == role
            assert client.get("/api/runs/usage", headers=headers).json()["total"]["requests"] == 1
    assert [r["model"] for r in sent] == [OPENAI_MODEL_ID, LUNA_MODEL_ID]
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    ("action", "all_users", "decision_scope"),
    [
        ("cancel", False, None),
        ("decline", False, None),
        ("decline", True, None),
        ("cancel", True, "single"),
        ("decline", True, "single"),
        ("cancel", True, "all"),
        ("decline", True, "all"),
        ("approve", True, "all"),
    ],
)
def test_android_auto_only_runs_the_tool_once_on_owner_approval_after_restart(
    postgres,
    proxy,
    engine,
    monkeypatch,
    gateway_api,
    budget_path,
    action,
    all_users,
    decision_scope,
):
    bank = Bank()
    monkeypatch.setattr(runs.Run, "_tools", lambda self: ([bank.spec()], []))
    if decision_scope == "all":
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    elif decision_scope == "single":
        monkeypatch.setenv(ANDROID_7C, str(scope_for("api", "dev1").user_id))
    android_auto(monkeypatch, all_users)
    sent, replies = gateway_api
    replies.append(response(model_call("pay", amount=3), model=LUNA_MODEL_ID))
    body = android_request(message="가상 이체")
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        waiting = wait_for_run(client, path, "waiting_approval", headers=auth, timeout=10)
        assert waiting["runtime"] == "7a" and waiting["llm_gateway"] == "auto"
        assert waiting.get("decision_policy") == ("7c" if decision_scope else None)
        assert not bank.sent
    monkeypatch.delenv(ANDROID_7C, raising=False)
    monkeypatch.delenv(ANDROID_7C_ALL, raising=False)
    monkeypatch.setenv(ANDROID_ALL, "0")
    android_gateway(monkeypatch, "")
    cancel = action == "cancel"
    approve = action == "approve"
    with shared_client(proxy) as client:
        if cancel:
            assert client.post(path + "/cancel", headers=auth).status_code == 200
        else:
            decision = {"approval_id": waiting["approval"]["approval_id"], "approve": approve}
            if approve:
                other = ANDROID | {"X-API-Key": issue(client, "dev2")["api_key"]}
                assert (
                    client.post(path + "/decision", headers=other, json=decision).status_code == 404
                )
                assert not bank.sent
            replies.append(response(message("처리 완료" if approve else "요청을 거절했습니다.")))
            assert client.post(path + "/decision", headers=auth, json=decision).status_code == 200
            assert client.post(path + "/decision", headers=auth, json=decision).status_code == 409
        status = "cancelled" if cancel else "completed"
        result = wait_for_run(client, path, status, headers=auth, timeout=10)
        assert result["runtime"] == "7a" and result["llm_gateway"] == "auto"
        assert result.get("decision_policy") == ("7c" if decision_scope else None)
    assert len(bank.sent) == (1 if approve else 0)
    assert len(sent) == (1 if cancel else 2)
    assert_completed_turns(postgres, body, 1 if cancel else 2)


@pytest.mark.runtime_db
@pytest.mark.parametrize("all_users", [False, True])
def test_android_gateway_leaves_bedrock_on_7a(
    postgres, proxy, engine, monkeypatch, gateway_api, budget_path, all_users
):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
    android_auto(monkeypatch, all_users)
    if all_users:
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
    monkeypatch.delenv("OPENAI_API_KEY")
    use(monkeypatch, script("기존 모델"))
    body = android_request()
    with shared_client(proxy) as client:
        auth = ANDROID | {"X-API-Key": issue(client)["api_key"]}
        start = client.post("/api/runs", headers=auth, json=body).raise_for_status().json()
        path = "/api/runs/" + start["run_id"]
        final = wait_for_run(client, path, "completed", headers=auth, timeout=10)
        assert final["mode"] == "bedrock" and final["runtime"] == "7a"
        assert final.get("decision_policy") == ("7c" if all_users else None)
        assert "llm_gateway" not in final and not gateway_api[0]
    assert_completed_turns(postgres, body, 1)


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
@pytest.mark.parametrize("damage", [None, "missing_turn", "changed_request"])
def test_interrupted_worker_is_not_replayed_on_restart(postgres, monkeypatch, damage):
    entered = Event()
    calls = []

    async def block(*args, **kwargs):
        calls.append(1)
        entered.set()
        await asyncio.wait_for(asyncio.Future(), timeout=10)

    monkeypatch.setattr(DemoModel, "ainvoke", block)
    body = request()
    changed = request(body["message"])
    with local_client() as client:
        path = begin(client, body)
        assert entered.wait(5)
        run_id = path.split("/")[-1]
        if damage:
            value = resume_snapshot(postgres, run_id)["value"]
            if damage == "missing_turn":
                del value["worker_turn"]
            else:
                value["request_id"] = changed["request_id"]
            client.portal.call(client.app_state["storage"].store.aput, RUNS, run_id, value)
    with local_client() as client:
        if damage:
            assert turns(postgres)[0]["result_id"] is None
            assert UUID(run_id) not in client.app_state["runs"]
            assert client.post("/runs", json=direct(body)).status_code == 503
            assert client.post(QUEUE, json=body).status_code == 503
            if damage == "changed_request":
                assert client.post("/runs", json=direct(changed)).status_code == 503
                assert client.post(QUEUE, json=changed).status_code == 503
            client.portal.call(client.app_state["storage"].store.adelete, RUNS, run_id)
            client.portal.call(client.app_state["storage"].saver.adelete_thread, run_id)
        else:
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
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        assert admitted.wait(5)
        assert client.get(path).json()["progress_preview"]["stage"] == "queued"
        assert begin(client, body) == path
        # 유일한 자리를 Worker 배정 대기 중인 실행이 막지 않는다.
        normal = client.post("/runs", json={"message": "월요일 일정", "mode": "mock"})
        assert normal.status_code == 202
        wait_for_run(client, "/runs/" + normal.json()["run_id"], "completed")
        assert client.post(path + "/cancel").raise_for_status().json()["status"] == "cancelled"
    (ended,) = turns(postgres)
    assert ended["state"] == "ended" and ended["entry_id"] is None


@pytest.mark.runtime_db
@pytest.mark.parametrize("winner", ["direct", "7a"])
def test_competing_starts_and_duplicate_approval_have_one_owner(postgres, monkeypatch, winner):
    body = request("가상 이체")
    bank = Bank()
    model = script([call(amount=3)], "처리 완료")
    use(monkeypatch, model, bank.spec())
    paused, release = Event(), Event()
    entries = []
    drive = runs.Run._drive

    async def observe(run, *args):
        lease = active_turn.get()
        entries.append((run.id, lease.work.ticket.claim_id if lease else None))
        return await drive(run, *args)

    monkeypatch.setattr(runs.Run, "_drive", observe)
    with local_client() as client:
        # 큐 준비 중 직접 실행이 등록되거나, 7a 등록 직후 첫 저장이 지연되는 순서.
        if winner == "direct":
            prepare = queued_turn.TurnQueue.prepare

            async def pause(queue, scope):
                await prepare(queue, scope)
                paused.set()
                await until(release.is_set)

            monkeypatch.setattr(queued_turn.TurnQueue, "prepare", pause)
        else:
            store = type(client.app_state["storage"].store)
            put = store.aput

            async def pause_write(self, namespace, key, value, **kwargs):
                if namespace == RUNS and value.get("request_id") == body["request_id"]:
                    paused.set()
                    await until(release.is_set)
                return await put(self, namespace, key, value, **kwargs)

            monkeypatch.setattr(store, "aput", pause_write)

        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(client.post, QUEUE, json=body)
            try:
                assert paused.wait(10)
                normal = client.post("/runs", json=direct(body))
            finally:
                release.set()
            queued = pending.result()
            accepted, refused = (normal, queued) if winner == "direct" else (queued, normal)
            assert accepted.status_code == 202 and refused.status_code == 409
            run_id = accepted.json()["run_id"]
            path = "/runs/" + run_id
            waiting = wait_for_run(client, path, "waiting_approval", timeout=10)
            assert waiting.get("runtime") == (None if winner == "direct" else "7a")
            data = {"approval_id": waiting["approval"]["approval_id"], "approve": True}
            decisions = [pool.submit(client.post, path + "/decision", json=data) for _ in range(2)]
            assert sorted(job.result().status_code for job in decisions) == [200, 409]
        wait_for_run(client, path, "completed", timeout=10)
        replay = (
            client.post("/runs", json=direct(body))
            if winner == "direct"
            else client.post(QUEUE, json=body)
        )
        assert replay.json()["run_id"] == run_id
    assert len(bank.sent) == 1 and model.ainvoke.await_count == 2
    assert [entry[0] for entry in entries] == [UUID(run_id)] * 2
    if winner == "direct":
        assert all(ticket is None for _, ticket in entries) and not turns(postgres)
    else:
        assert len({ticket for _, ticket in entries if ticket}) == 2
        assert_completed_turns(postgres, body, 2)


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


@pytest.mark.runtime_db
def test_unconfirmed_queue_accepts_only_identical_retry(postgres, monkeypatch):
    with local_client() as client:
        body = request()
        store = type(client.app_state["storage"].store)
        put, get = store.aput, store.aget
        saved = []

        async def lose_reply(self, namespace, key, *args, **kwargs):
            result = await put(self, namespace, key, *args, **kwargs)
            if namespace == RUNS:
                saved.append(key)
                raise TimeoutError
            return result

        async def offline(self, namespace, key, *args, **kwargs):
            if namespace == RUNS:
                raise TimeoutError
            return await get(self, namespace, key, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(store, "aput", lose_reply)
            patch.setattr(store, "aget", offline)
            assert client.post(QUEUE, json=body).status_code == 503

        assert not client.app_state["runs"] and not turns(postgres)
        for change in (
            {"message": "다른 요청"},
            {"mode": "openai"},
            {"previous_run_id": str(uuid4())},
            {"agent_loop": "7c"},
        ):
            assert client.post(QUEUE, json=body | change).status_code == 409
        assert (
            client.post("/runs", json={k: v for k, v in body.items() if k != "runtime"}).status_code
            == 409
        )
        path = begin(client, body)
        assert path == "/runs/" + saved[0]
        wait_for_run(client, path, "completed")
        assert not client.app_state["storage"].unconfirmed
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_same_request_key_is_scoped_and_erased_for_one_owner(postgres, reopen, proxy):
    body = request()
    with shared_client(proxy) as client:
        first = client.post(QUEUE, json=body, headers=web()).raise_for_status().json()
        path = "/runs/" + first["run_id"]
        wait_for_run(client, path, "completed", headers=web(), timeout=10)
        other = web("dev2")
        assert client.get(path, headers=other).status_code == 404
        assert client.get(path + "/events", headers=other).status_code == 404
        assert client.post(path + "/cancel", headers=other).status_code == 404
        second = client.post(QUEUE, json=body, headers=other).raise_for_status().json()
        assert second["run_id"] != first["run_id"]
        wait_for_run(client, "/runs/" + second["run_id"], "completed", headers=other, timeout=10)

    async def erase():
        async with reopen() as storage, storage.store.conn.connection() as conn, conn.transaction():
            assert await erase_turns(conn, scope_for("basic", "dev1"))

    assert len(turns(postgres)) == 2
    asyncio.run(erase())
    (kept,) = turns(postgres)
    assert kept["result_id"] == UUID(second["run_id"])
    assert postgres.execute("SELECT count(*) FROM runtime.rt_receipt").fetchone() == (1,)
    assert postgres.execute("SELECT count(*) FROM runtime.rt_turn").fetchone() == (1,)


@pytest.mark.runtime_db
def test_web_sweep_requires_confirmed_exit_and_expired_lease(reopen):
    async def check():
        handler = Handler(
            "playground.turn", 1, frozenset({Producer.DIRECT}), complete, lambda *_: True
        )
        async with database(reopen, Registry(handler)) as (issuer, observer):
            worker = await activate(issuer)
            owner = actor()
            receipt = await issuer.direct(owner, Request(name=handler.name, input_id=uuid4()))
            ticket = await issuer.claim(worker, 0, uuid4())
            assert await issuer.enter(ticket, uuid4())
            jobs = _Jobs(observer.pool, observer.registry)
            await expire(issuer, ticket)
            assert not await jobs.sweep()
            assert not await jobs.released(ticket)
            async with jobs.pool.connection() as conn, conn.transaction():
                assert not await erase_turns(conn, owner)
            assert await issuer.confirm_exit(worker, uuid4())
            assert await jobs.sweep() == 1 and await jobs.released(ticket)
            state = await jobs.snapshot(owner, receipt.run_id)
            assert state.state == "ended" and state.outcome == "interrupted"
            assert not await jobs.sweep()

    asyncio.run(check())


@pytest.mark.runtime_db
def test_full_queue_does_not_consume_question_or_duplicate_answer(postgres, monkeypatch):
    with local_client() as client:
        body = request("일정 알려줘")
        path = begin(client, body)
        question = wait_for_run(client, path, "waiting_clarification", timeout=10)["clarification"]
        choice = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
        answer = {"question_id": question["question_id"], "option_id": choice["id"]}

        async def full(*args, **kwargs):
            raise Rejected(429, "USER_LIMIT")

        with monkeypatch.context() as patch:
            patch.setattr(queued_turn, "capacity", full)
            assert client.post(path + "/answer", json=answer).status_code == 429
            assert client.get(path).json()["clarification"] == question
            assert begin(client, body) == path

        direct = JobQueue.direct
        attempts = []

        async def race(self, scope, item, key, **options):
            attempts.append((item.input_id, key))
            if len(attempts) == 1:
                raise Rejected(429, "USER_LIMIT")
            return await direct(self, scope, item, key, **options)

        monkeypatch.setattr(JobQueue, "direct", race)
        assert client.post(path + "/answer", json=answer).status_code == 200
        final = wait_for_run(client, path, "completed", timeout=10)
        assert "팀 회의" in final["message"]
        assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert_completed_turns(postgres, body, 2)


def pending_input(client, body, monkeypatch, action):
    bank = Bank()
    if action == "changed_choice":
        first = question(options=["화요일", "수요일"])
    else:
        first = question() if action == "answer" else call(amount=3)
    model = script([first], "처리 완료")
    use(monkeypatch, model, bank.spec())
    path = begin(client, body)
    if action in ("answer", "changed_choice"):
        view = wait_for_run(client, path, "waiting_clarification", timeout=10)
        data = {"question_id": view["clarification"]["question_id"], "text": "화요일"}
        if action == "changed_choice":
            data = {"question_id": data["question_id"], "option_id": "opt_1"}
        url = path + "/answer"
    else:
        view = wait_for_run(client, path, "waiting_approval", timeout=10)
        data = {"approval_id": view["approval"]["approval_id"], "approve": action == "approve"}
        url = path + "/decision"
    return path, url, data, model, bank


RESUME_SNAPSHOT = """
    SELECT s.value, s.updated_at, s.expires_at, t.request->>'input_id' AS input_id,
           h.run_id AS queue_id, (SELECT count(*) FROM runtime.rt_task) AS tasks,
           (SELECT count(*) FROM runtime.rt_receipt) AS receipts
    FROM runtime.store s
    LEFT JOIN runtime.rt_task t ON t.owner=s.value->'task'->'scope'
        AND t.producer='direct' AND t.source_key=s.value->>'worker_turn'
    LEFT JOIN runtime.rt_run r ON r.task_id=t.task_id
    LEFT JOIN runtime.rt_receipt h ON h.owner=t.owner AND h.kind='request'
        AND h.key_id::text=t.source_key AND h.run_id=r.run_id AND h.state='accepted'
    WHERE s.prefix='runs' AND s.key=%s
"""


def resume_snapshot(postgres, run_id):
    # 별도 읽기 연결의 단일 시점에서 원 실행과 그 턴의 접수 영수증을 함께 본다.
    with postgres.cursor(row_factory=dict_row) as cur:
        cur.execute(RESUME_SNAPSHOT, (run_id,))
        return cur.fetchone()


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    "damage",
    [
        "duplicate",
        "missing_turn",
        "invalid_turn",
        "missing_request",
        "missing_both",
        "missing_source",
    ],
)
def test_restore_isolates_ambiguous_paths_before_approval_or_resubmission(
    postgres, monkeypatch, damage
):
    body = request("가상 이체")
    bank = Bank()
    drafts = [[call(amount=3)]]
    if damage == "duplicate":
        drafts.append([call(amount=4)])
    model = script(*drafts, "다른 요청", "정리 후 새 요청")
    use(monkeypatch, model, bank.spec())
    held = {}
    with local_client() as client:
        if damage == "duplicate":
            normal = client.post("/runs", json=direct(body)).raise_for_status().json()
            original = "/runs/" + normal["run_id"]
            held[original] = wait_for_run(client, original, "waiting_approval")["approval"]
        queued = request(body["message"]) if damage == "duplicate" else body
        path = begin(client, queued)
        held[path] = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        run_id = path.rsplit("/", 1)[1]
        run = client.app_state["runs"][UUID(run_id)]
        client.portal.call(until, lambda: run.worker.done())
        value = resume_snapshot(postgres, run_id)["value"]
        if damage == "duplicate":
            value["request_id"] = body["request_id"]
        elif damage == "invalid_turn":
            value["worker_turn"] = "broken"
        if damage in ("missing_turn", "missing_both"):
            del value["worker_turn"]
        if damage in ("missing_request", "missing_both"):
            del value["request_id"]
        if damage == "missing_source":
            del value["task"]["source"]
        client.portal.call(client.app_state["storage"].store.aput, RUNS, run_id, value)
    assert_completed_turns(postgres, body, 1)
    before = {url.split("/")[-1]: resume_snapshot(postgres, url.split("/")[-1]) for url in held}
    with local_client() as client:
        for url, approval in held.items():
            assert UUID(url.split("/")[-1]) not in client.app_state["runs"]
            data = {"approval_id": approval["approval_id"], "approve": True}
            assert client.post(url + "/decision", json=data).status_code == 404
        assert client.post("/runs", json=direct(body)).status_code == 503
        assert client.post(QUEUE, json=body).status_code == 503
        if damage == "duplicate":
            assert client.post("/runs", json=direct(queued)).status_code == 503
            assert client.post(QUEUE, json=queued).status_code == 503
        assert not bank.sent and model.ainvoke.await_count == len(held)
        assert {key: resume_snapshot(postgres, key) for key in before} == before
        other = client.post("/runs", json=direct(request())).raise_for_status().json()
        wait_for_run(client, "/runs/" + other["run_id"], "completed")
        storage = client.app_state["storage"]
        for key in before:
            assert client.post("/runs", json=direct(body)).status_code == 503
            client.portal.call(storage.store.adelete, RUNS, key)
            client.portal.call(storage.saver.adelete_thread, key)
        fresh = client.post("/runs", json=direct(body)).raise_for_status().json()
        assert fresh["run_id"] not in before
        wait_for_run(client, "/runs/" + fresh["run_id"], "completed")
    assert not bank.sent and model.ainvoke.await_count == len(held) + 2
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
def test_queued_question_expires_after_worker_released(postgres, monkeypatch):
    model = script([question()])
    use(monkeypatch, model)
    monkeypatch.setattr(clarification, "CLARIFICATION_TTL", timedelta(milliseconds=100))
    with local_client() as client:
        path = begin(client, request("가상 요청"))
        run = client.app_state["runs"][UUID(path.rsplit("/", 1)[1])]
        client.portal.call(until, lambda: run.result)
        view = wait_for_run(client, path, "cancelled", timeout=10)
        assert "만료" in view["message"] and model.ainvoke.await_count == 1
    assert not resume_snapshot(postgres, view["run_id"])
    assert turns(postgres)[0]["released"]


@pytest.mark.runtime_db
@pytest.mark.parametrize("lost_ack", [False, True])
def test_retry_terminal_save_holds_original_worker(postgres, monkeypatch, lost_ack):
    saves = []
    reads = []
    stored = runs.Run._stored
    original = TurnLease.save
    model = script("처리 완료")
    use(monkeypatch, model)

    async def fail_once(self, value):
        if "terminal" in value:
            saves.append(self.work.ticket.claim_id)
            if len(saves) == 1:
                if lost_ack:
                    await original(self, value)
                raise TimeoutError
        await original(self, value)

    async def missing_reply(self, marker):
        if lost_ack and "terminal" in marker:
            reads.append(marker)
            if len(reads) == 1:
                return None
        return await stored(self, marker)

    monkeypatch.setattr(runs.Run, "_stored", missing_reply)
    monkeypatch.setattr(TurnLease, "save", fail_once)
    monkeypatch.setattr(runs, "END_RETRY_SECONDS", 0.01)
    with local_client() as client:
        body = request("가상 요청")
        path = begin(client, body)
        assert wait_for_run(client, path, "completed", timeout=10)["message"] == "처리 완료"
    assert len(saves) == (1 if lost_ack else 2) and len(set(saves)) == 1
    assert len(reads) == (2 if lost_ack else 0) and model.ainvoke.await_count == 1
    assert_completed_turns(postgres, body, 1)


@pytest.mark.runtime_db
@pytest.mark.parametrize("evicted", [False, True])
def test_dispatcher_loss_does_not_replace_active_run_with_failure(postgres, monkeypatch, evicted):
    entered, offline = Event(), Event()

    async def block(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    async def unavailable(self, turn):
        await until(offline.is_set)
        raise queued_turn.QueueUnavailable

    cancellations = []
    decide = _Jobs.decide

    async def observe_cancel(self, scope, run_id, command, **kwargs):
        try:
            result = await decide(self, scope, run_id, command, **kwargs)
        except Rejected as exc:
            cancellations.append((run_id, command, exc.code))
            raise
        cancellations.append((run_id, command, "accepted"))
        return result

    monkeypatch.setattr(_Jobs, "decide", observe_cancel)
    monkeypatch.setattr(DemoModel, "ainvoke", block)
    monkeypatch.setattr(queued_turn.TurnQueue, "_wait", unavailable)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        run_id = path.rsplit("/", 1)[1]
        run = client.app_state["runs"][UUID(run_id)]
        assert entered.wait(5)
        original = resume_snapshot(postgres, run_id)
        offline.set()
        client.portal.call(until, lambda: run.worker.done())
        assert run.expired and not run.result
        # 작업 종료가 _retire의 취소보다 빠르면 ENDED로 거절되어 영수증을 발급하지 않는다.
        ((queue_id, command, outcome),) = cancellations
        assert queue_id == original["queue_id"] and command.action == "cancel"
        assert outcome in ("accepted", "ENDED")
        assert postgres.execute(
            "SELECT state FROM runtime.rt_run WHERE run_id=%s", (queue_id,)
        ).fetchone() == ("ended",)
        expected = [(command.command_id, "accepted", "cancel")] if outcome == "accepted" else []
        cancelled = resume_snapshot(postgres, run_id)
        assert cancelled == {**original, "receipts": original["receipts"] + len(expected)}
        actual = postgres.execute(
            """
            SELECT h.key_id, h.state, c.decision->>'action'
            FROM runtime.rt_receipt h
            JOIN runtime.rt_client_command c
              ON c.owner=h.owner AND c.command_id=h.key_id AND c.run_id=h.run_id
            WHERE h.run_id=%s AND h.kind='command'
            """,
            (queue_id,),
        ).fetchall()
        assert actual == expected
        if evicted:
            client.app_state["runs"].pop(run.id)
        assert client.post("/runs", json=direct(body)).status_code == 503
        assert client.post(QUEUE, json=body).status_code == 503
        assert resume_snapshot(postgres, run_id) == cancelled
        if not evicted:
            client.portal.call(client.app_state["storage"].store.adelete, RUNS, run_id)
            use(monkeypatch, script("새 요청"))
            new = client.post("/runs", json=direct(body)).raise_for_status().json()
            assert new["run_id"] != run_id
            wait_for_run(client, "/runs/" + new["run_id"], "completed")
            return
    saved = resume_snapshot(postgres, run_id)
    assert saved and original
    assert all(saved[k] == original[k] for k in ("value", "updated_at", "expires_at", "queue_id"))


@pytest.mark.runtime_db
def test_unentered_resume_waits_for_exit_and_reuses_same_job(postgres, monkeypatch):
    claim = JobQueue.claim
    with monkeypatch.context() as paused, local_client() as client:
        path, url, data, model, bank = pending_input(
            client, request("가상 요청"), monkeypatch, "answer"
        )
        paused.setattr(JobQueue, "claim", AsyncMock(return_value=None))
        assert client.post(url, json=data).status_code == 200
        storage = client.app_state["storage"]
        issuer = JobQueue(storage.store.conn, storage.turns._jobs.registry)
        instance = client.portal.call(activate, issuer)
        ticket = client.portal.call(claim, issuer, instance, 0, uuid4())
        saved = resume_snapshot(postgres, path.rsplit("/", 1)[1])
        assert ticket and ticket.run_id == saved["queue_id"]
    with local_client() as client:
        queue = client.app_state["storage"].turns
        client.portal.call(until, queue._workers.ready.is_set)
        assert ticket.run_id in queue._jobs.unconfirmed and model.ainvoke.await_count == 1
        assert client.portal.call(queue._jobs.confirm_exit, instance, uuid4())
        assert not client.portal.call(queue._jobs.sweep)
        assert not client.portal.call(queue._jobs.released, ticket)
        client.portal.call(expire, queue._jobs, ticket)
        assert wait_for_run(client, path, "completed", timeout=10)["message"] == "처리 완료"
        assert not client.portal.call(queue._jobs.renew, ticket)
    assert model.ainvoke.await_count == 2 and not bank.sent
    assert postgres.execute(
        """SELECT job_id, generation, entry_id IS NOT NULL, released FROM runtime.rt_ticket
           WHERE run_id=%s ORDER BY generation""",
        (ticket.run_id,),
    ).fetchall() == [(ticket.job_id, 1, False, True), (ticket.job_id, 2, True, True)]


@pytest.mark.runtime_db
def test_worker_lost_during_phone_setup_never_dials(postgres, monkeypatch):
    preparing, release = Event(), Event()
    tickets = []

    async def setup():
        tickets.append(active_turn.get().work)
        preparing.set()
        await until(release.is_set)
        return 1, 2, 3

    kat = Mock(setup=setup, make_phone_call=AsyncMock())
    phone = PhoneService(kat)
    model = script([call("make_phone_call", phone_number="01000000000", objective="가상 문의")])
    use(monkeypatch, model, phone_tool(phone))
    with local_client() as client:
        path = begin(client, request("가상 요청"))
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        try:
            data = {"approval_id": approval["approval_id"], "approve": True}
            assert client.post(path + "/decision", json=data).status_code == 200
            assert preparing.wait(5)
            (work,) = tickets
            jobs = client.app_state["storage"].turns._jobs
            client.portal.call(
                jobs.decide,
                work.scope,
                work.ticket.run_id,
                Decision(command_id=uuid4(), action="cancel"),
            )
        finally:
            release.set()
        client.portal.call(phone.drain)
        kat.make_phone_call.assert_not_awaited()
        assert "발신하지 않았습니다" in phone.calls[UUID(approval["action"]["operation_id"])].error
    assert model.ainvoke.await_count == 1


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    "case",
    ["found", "wrong_operation", "unavailable", "missing_checkpoint", "other_claim", "cancel"],
)
def test_interrupted_change_only_looks_up_the_original_action(postgres, monkeypatch, case):
    body = request("가상 요청")
    with local_client() as client:
        path, url, data, model, bank = pending_input(client, body, monkeypatch, "approve")
        bank.block = True
        assert client.post(url, json=data).status_code == 200
        client.portal.call(until, lambda: bank.sent)
        (sent,) = bank.sent
        run_id = path.rsplit("/", 1)[1]
        saved = resume_snapshot(postgres, run_id)
        assert saved["value"]["worker_operation"] == str(sent.operation_id)
        assert saved["value"]["worker_claim"]
        if case == "cancel":
            assert client.post(path + "/cancel").json()["status"] == "cancelled"
        elif case == "other_claim":
            value = saved["value"] | {"worker_claim": str(uuid4())}
            client.portal.call(client.app_state["storage"].store.aput, RUNS, run_id, value)
        elif case == "missing_checkpoint":
            client.portal.call(client.app_state["storage"].saver.adelete_thread, run_id)

    async def recover(action):
        if case == "unavailable":
            raise TimeoutError
        return ToolResult(
            operation_id=uuid4() if case == "wrong_operation" else action.operation_id,
            outcome="succeeded",
        )

    lookup = AsyncMock(side_effect=recover)
    bank.block = False
    use(monkeypatch, model, replace(bank.spec(), recover=lookup))
    with local_client() as client:
        if case == "cancel":
            assert UUID(run_id) not in client.app_state["runs"]
        else:
            view = wait_for_run(client, path, "partial_failed", timeout=10)
            assert view["runtime"] == "7a" and "다시 실행하지 않았습니다" in view["message"]
            assert ("성공했습니다" if case == "found" else "확인할 수 없습니다") in view["message"]
    if case in ("other_claim", "missing_checkpoint", "cancel"):
        lookup.assert_not_awaited()
    else:
        lookup.assert_awaited_once_with(sent)
    assert bank.sent == [sent] and model.ainvoke.await_count == 1
    assert len(turns(postgres)) == 2


@pytest.mark.runtime_db
@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_after_confirmed_change_does_not_repeat_lookup_or_model(
    postgres, monkeypatch, committed
):
    entered = Event()
    writes = []
    original = TurnLease._record

    async def unconfirmed(self, action, outcome):
        if outcome is not None:
            writes.append(action.operation_id)
            if len(writes) == 1:
                if committed:
                    await original(self, action, outcome)
                raise TimeoutError
        await original(self, action, outcome)

    monkeypatch.setattr(TurnLease, "_record", unconfirmed)

    async def block(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    with local_client() as client:
        path, url, data, model, bank = pending_input(
            client, request("가상 요청"), monkeypatch, "approve"
        )
        model.ainvoke.side_effect = block
        assert client.post(url, json=data).status_code == 200
        assert entered.wait(5)
        saved = resume_snapshot(postgres, path.rsplit("/", 1)[1])
        assert saved["value"]["worker_outcome"] == "succeeded"

    lookup = AsyncMock()
    use(monkeypatch, model, replace(bank.spec(), recover=lookup))
    with local_client() as client:
        view = wait_for_run(client, path, "partial_failed", timeout=10)
        assert "성공했습니다" in view["message"]
    lookup.assert_not_awaited()
    assert len(bank.sent) == 1 and model.ainvoke.await_count == 2
    assert writes == [bank.sent[0].operation_id] * 2
    assert len(turns(postgres)) == 2


@pytest.mark.runtime_db
@pytest.mark.parametrize("message", ["일정 알려줘", "월요일 일정"])
@pytest.mark.parametrize("lost_ack", [False, True])
def test_volatile_worker_cannot_publish_after_losing_ticket(
    postgres, monkeypatch, message, lost_ack
):
    write = InMemoryStore.aput
    monkeypatch.setattr(WorkerPool, "_interrupt", lambda *_: None)
    revoked = Event()

    async def delayed(self, namespace, key, value, *args, **kwargs):
        await write(self, namespace, key, value, *args, **kwargs)
        if (
            namespace == RUNS
            and (lease := active_turn.get())
            and (value.get("waiting") or "terminal" in value)
        ):
            work = lease.work
            await jobs.decide(
                work.scope, work.ticket.run_id, Decision(command_id=uuid4(), action="cancel")
            )
            revoked.set()
            if lost_ack:
                raise TimeoutError

    monkeypatch.setattr(InMemoryStore, "aput", delayed)
    with local_client() as client:
        jobs = client.app_state["storage"].turns._jobs
        path = begin(client, request(message, agent_loop="7c"))
        run_id = path.rsplit("/", 1)[1]
        run = client.app_state["runs"][UUID(run_id)]
        assert revoked.wait(5)
        client.portal.call(until, lambda: run.worker.done())
        assert run.expired and not run.waiting and not run.result
    assert not resume_snapshot(postgres, run_id)
    assert message not in str(turns(postgres))


@pytest.mark.runtime_db
@pytest.mark.parametrize("at", ["model", "wait", "terminal", "venue"])
def test_old_worker_cannot_publish_after_queue_cancellation(postgres, monkeypatch, at):
    model = script([call(amount=3)] if at != "terminal" else "처리 완료")
    bank = Bank()
    use(monkeypatch, model, bank.spec())
    revoked = Event()
    seeded = Event()
    save = TurnLease.save
    invoke = model.ainvoke

    async def revoke(lease):
        work = lease.work
        await jobs.decide(
            work.scope, work.ticket.run_id, Decision(command_id=uuid4(), action="cancel")
        )
        revoked.set()

    async def delayed_save(self, value):
        if (at == "wait" and value.get("waiting")) or (at == "terminal" and "terminal" in value):
            await revoke(self)
        await save(self, value)

    async def delayed_reply(*args, **kwargs):
        reply = await invoke(*args, **kwargs)
        if at == "venue":
            await until(seeded.is_set)
            ledger = await book.read()
            await revoke(active_turn.get())
            with pytest.raises(WaitConflict):
                await book._save(
                    ledger.model_copy(update={"source": FixtureRequest(request_id=uuid4())})
                )
        if at == "model":
            await revoke(active_turn.get())
            with pytest.raises(WaitConflict):
                await check_input()
        return reply

    model.ainvoke = delayed_reply
    # 취소 알림을 놓쳐서 이전 Worker가 계속 실행되는 상황에서도 DB가 쓰기를 막아야 한다.
    monkeypatch.setattr(WorkerPool, "_interrupt", lambda *_: None)
    monkeypatch.setattr(TurnLease, "save", delayed_save)
    with local_client() as client:
        jobs = client.app_state["storage"].turns._jobs
        path = begin(client, request("가상 요청"))
        run_id = path.rsplit("/", 1)[1]
        run = client.app_state["runs"][UUID(run_id)]
        if at == "venue":
            book = Book(client.app_state["storage"], run.task.scope)
            original = client.portal.call(
                book.seed, FixtureRequest(request_id=uuid4()), datetime.now(UTC)
            )
            seeded.set()
        assert revoked.wait(5)
        client.portal.call(until, lambda: run.worker.done())
        assert run.expired and not run.result and not run.waiting
        assert not bank.sent and invoke.await_count == 1
        if at == "venue":
            assert client.portal.call(book.read).round_id == original.round_id
    saved = resume_snapshot(postgres, run_id)
    assert saved and not saved["value"]["waiting"] and not saved["value"]["approval"]
    (row,) = turns(postgres)
    assert row["outcome"] == "cancelled" and row["released"]


def confirmation_gate(monkeypatch):
    confirm = ResumeWrite.confirm
    online, probes = Event(), []

    async def lookup(self, jobs):
        probes.append(self.value["worker_turn"])
        if not online.is_set():
            raise TimeoutError
        return await confirm(self, jobs)

    monkeypatch.setattr(ResumeWrite, "confirm", lookup)
    return online, probes


def assert_resumed_once(model, bank, action, data):
    assert model.ainvoke.await_count == 2 and len(bank.sent) == int(action == "approve")
    if action == "answer":
        assert json.loads(model.ainvoke.await_args.args[0][-1].text) == {"answer": data["text"]}


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    "action,delayed",
    [("answer", False), ("approve", False), ("reject", False), ("answer", True), ("approve", True)],
)
def test_resume_rollback_preserves_wait_and_allows_one_retry(
    postgres, monkeypatch, action, delayed
):
    body = request("가상 요청")
    with local_client() as client:
        path, url, data, model, bank = pending_input(client, body, monkeypatch, action)
        view = client.get(path).raise_for_status().json()
        run_id = view["run_id"]
        before = resume_snapshot(postgres, run_id)
        assert before["value"]["waiting"] and before["queue_id"]
        assert before["tasks"] == before["receipts"] == 1
        save = ResumeWrite.save
        observations = []

        async def interrupt(self, cur):
            await save(self, cur)
            await cur.execute(RESUME_SNAPSHOT, (run_id,))
            staged = await cur.fetchone()
            outside = await asyncio.to_thread(resume_snapshot, postgres, run_id)
            observations.append((staged, outside))
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(ResumeWrite, "save", interrupt)
            online, probes = confirmation_gate(patch)
            if not delayed:
                online.set()
            assert client.post(url, json=data).status_code == 503
            if delayed:
                assert client.get(path).status_code == 503
                assert client.post(url, json=data).status_code == 503
                online.set()
            restored = wait_for_run(client, path, view["status"], timeout=10)

        ((staged, outside),) = observations
        assert set(probes) == {staged["value"]["worker_turn"]}
        assert staged["tasks"] == staged["receipts"] == 2 and staged["queue_id"]
        assert staged["value"]["resume_input"] == staged["input_id"]
        assert not staged["value"]["waiting"]
        assert staged["value"]["worker_turn"] != before["value"]["worker_turn"]
        assert outside == before == resume_snapshot(postgres, run_id)
        field = "clarification" if action == "answer" else "approval"
        assert restored[field] == view[field]
        run = client.app_state["runs"][UUID(run_id)]
        assert str(run._turn_key) == before["value"]["worker_turn"]
        assert not run.expiry.cancelled()
        assert model.ainvoke.await_count == 1 and not bank.sent
        assert client.post(url, json=data).status_code == 200
        assert client.post(url, json=data).status_code == 409
        assert wait_for_run(client, path, "completed", timeout=10)["message"] == "처리 완료"
    assert_resumed_once(model, bank, action, data)
    assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
@pytest.mark.parametrize("action", ["answer", "approve"])
@pytest.mark.parametrize("resolution", ["immediate", "delayed", "cancel"])
def test_resume_lost_commit_reply_never_submits_again(postgres, monkeypatch, action, resolution):
    body = request("가상 요청")
    direct = JobQueue.direct
    attempts, issued = [], []
    online, probes = confirmation_gate(monkeypatch)
    if resolution == "immediate":
        online.set()

    with local_client() as client:
        path, url, data, model, bank = pending_input(client, body, monkeypatch, action)
        run_id = path.rsplit("/", 1)[1]

        async def lose(self, scope, item, key, **options):
            attempts.append(key)
            receipt = await direct(self, scope, item, key, **options)
            saved = await asyncio.to_thread(resume_snapshot, postgres, run_id)
            issued.append((receipt, key, item.input_id, saved))
            raise Rejected(503, "SUBMIT_UNCONFIRMED")

        monkeypatch.setattr(JobQueue, "direct", lose)
        reply = client.post(url, json=data)
        assert reply.status_code == (200 if resolution == "immediate" else 503)
        ((receipt, key, input_id, saved),) = issued
        assert saved["tasks"] == saved["receipts"] == 2 and saved["queue_id"] == receipt.run_id
        assert not saved["value"]["waiting"] and saved["value"]["worker_turn"] == str(key)
        assert saved["value"]["resume_input"] == saved["input_id"] == str(input_id)
        if action == "answer":
            assert saved["value"]["answer"]["text"] == data["text"]
        else:
            assert saved["value"]["approval"]["status"] == "approved"
        if not online.is_set():
            assert client.get(path).status_code == 503
            assert client.post(url, json=data).status_code == 503
            assert model.ainvoke.await_count == 1 and not bank.sent
            assert postgres.execute(
                """SELECT state FROM runtime.rt_run r WHERE run_id=%s
                   AND NOT EXISTS (SELECT FROM runtime.rt_ticket t WHERE t.run_id=r.run_id)""",
                (receipt.run_id,),
            ).fetchone() == ("ready",)
            if resolution == "cancel":
                assert (
                    client.post(path + "/cancel").raise_for_status().json()["status"] == "cancelled"
                )
            online.set()
        status = "cancelled" if resolution == "cancel" else "completed"
        wait_for_run(client, path, status, timeout=10)
        assert client.post(url, json=data).status_code == 409
    assert set(probes) == {str(key)} and attempts == [key]
    if resolution == "cancel":
        assert model.ainvoke.await_count == 1 and not bank.sent
        rows = turns(postgres)
        assert len(rows) == 2 and all(row["state"] == "ended" for row in rows)
    else:
        assert_resumed_once(model, bank, action, data)
        assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
def test_failed_settlement_lookup_preserves_next_approval(postgres, monkeypatch):
    bank = Bank()
    model = script([question()], [call(amount=3)], "처리 완료")
    use(monkeypatch, model, bank.spec())
    body = request("가상 요청")
    failed = Event()
    snapshot = JobQueue.snapshot
    settle = JobQueue.settle
    with local_client() as client:
        path = begin(client, body)
        view = wait_for_run(client, path, "waiting_clarification", timeout=10)
        run = client.app_state["runs"][UUID(view["run_id"])]

        async def delayed(self, ticket, result):
            if run.waiting and run.approval:
                async with asyncio.timeout(5):
                    while not failed.is_set():
                        await asyncio.sleep(0.01)
            return await settle(self, ticket, result)

        async def unavailable(self, scope, run_id):
            status = await snapshot(self, scope, run_id)
            if status.state == "busy" and run.waiting and run.approval and not failed.is_set():
                failed.set()
                raise Rejected(503, "LOOKUP_UNAVAILABLE")
            return status

        monkeypatch.setattr(JobQueue, "settle", delayed)
        monkeypatch.setattr(JobQueue, "snapshot", unavailable)
        data = {"question_id": view["clarification"]["question_id"], "text": "화요일"}
        assert client.post(path + "/answer", json=data).status_code == 200
        assert failed.wait(10)
        approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
        saved = resume_snapshot(postgres, view["run_id"])
        assert saved["value"]["approval"]["approval_id"] == approval["approval_id"]
        decision = {"approval_id": approval["approval_id"], "approve": True}
        assert client.post(path + "/decision", json=decision).status_code == 200
        wait_for_run(client, path, "completed", timeout=10)
    assert len(bank.sent) == 1
    assert_completed_turns(postgres, body, 3)


@pytest.mark.runtime_db
def test_cancel_before_approval_confirmation_does_not_publish_rolled_back_decision(
    postgres, monkeypatch
):
    save = ResumeWrite.save

    async def interrupt(self, cur):
        await save(self, cur)
        raise TimeoutError

    with local_client() as client:
        path, url, data, model, bank = pending_input(
            client, request("가상 요청"), monkeypatch, "approve"
        )
        approval = client.get(path).json()["approval"]
        monkeypatch.setattr(ResumeWrite, "save", interrupt)
        confirmation_gate(monkeypatch)
        assert client.post(url, json=data).status_code == 503
        assert resume_snapshot(postgres, path.rsplit("/", 1)[1])["value"]["waiting"]
        cancelled = client.post(path + "/cancel").raise_for_status().json()
        assert cancelled["status"] == "cancelled" and cancelled["approval"] == approval
        activity = client.get("/runs/activities").raise_for_status().json()["items"][0]
        assert activity.get("last_approval") is None
    assert len(turns(postgres)) == 1 and not bank.sent and model.ainvoke.await_count == 1


@pytest.mark.runtime_db
@pytest.mark.parametrize(
    "action",
    ["answer", "approve", "reject", "missing_checkpoint", "changed_choice", "startup_error"],
)
def test_restart_uses_the_committed_unclaimed_turn(postgres, monkeypatch, action):
    body = request("가상 요청")

    async def pause_dispatch(*args, **kwargs):
        return None

    # 접수는 실제 DB에 확정하고 선점만 보류한 상태에서 기존 서버를 종료한다.
    with monkeypatch.context() as paused:
        with local_client() as client:
            kind = {"missing_checkpoint": "approve", "startup_error": "answer"}.get(action, action)
            path, url, data, model, bank = pending_input(client, body, monkeypatch, kind)
            paused.setattr(JobQueue, "claim", pause_dispatch)
            assert client.post(url, json=data).status_code == 200
            saved = resume_snapshot(postgres, path.rsplit("/", 1)[1])
            assert saved["value"]["resume_input"] == saved["input_id"]
            assert saved["queue_id"] and saved["tasks"] == 2
            assert model.ainvoke.await_count == 1 and not bank.sent
            if action == "missing_checkpoint":
                client.portal.call(
                    client.app_state["storage"].saver.adelete_thread, saved["value"]["run_id"]
                )
            if action == "changed_choice":
                value = saved["value"]
                value["clarification"]["preview"]["options"][0]["label"] = "목요일"
                client.portal.call(
                    client.app_state["storage"].store.aput, RUNS, value["run_id"], value
                )
    before = postgres.execute(
        "SELECT job_id,state FROM runtime.rt_run WHERE run_id=%s", (saved["queue_id"],)
    ).fetchone()
    assert before[0] and before[1] == "ready"
    if action == "startup_error":
        register = JobQueue.register
        sweep = _Jobs.sweep
        instances = []

        async def retry_registration(self):
            if not instances:
                instances.append(None)
                raise TimeoutError
            instance = await register(self)
            instances.append(instance)
            return instance

        async def retry_sweep(self):
            if len(instances) == 2:
                raise TimeoutError
            return await sweep(self)

        monkeypatch.setattr(JobQueue, "register", retry_registration)
        monkeypatch.setattr(_Jobs, "sweep", retry_sweep)
    with local_client() as client:
        if action in ("missing_checkpoint", "changed_choice"):
            wait_for_run(client, path, "failed", timeout=10)
            assert model.ainvoke.await_count == 1 and not bank.sent
            assert client.post(url, json=data).status_code == 409
            return
        if action == "approve":
            # 복원한 승인은 취소 응답이 유실됐을 가능성 때문에 기존 방식대로 재확인한다.
            approval = wait_for_run(client, path, "waiting_approval", timeout=10)["approval"]
            assert approval["approval_id"] != data["approval_id"]
            assert approval["recovery_reason"] == "unconfirmed_decision"
            assert not bank.sent
            assert client.post(url, json=data).status_code == 409
            decision = {"approval_id": approval["approval_id"], "approve": True}
            assert client.post(url, json=decision).status_code == 200
        final = wait_for_run(client, path, "completed", timeout=10)
        assert final["message"] == "처리 완료"
        assert client.post(url, json=data).status_code == 409
    if action == "startup_error":
        assert len(instances) == 3
        # 세 번째 기동의 정리 주기가 이미 지난 경우 종료 행도 삭제된다.
        assert postgres.execute(
            "SELECT status FROM runtime.rt_instance WHERE instance_id=%s", (instances[1],)
        ).fetchone() in (None, ("stopped",))
    assert_resumed_once(model, bank, kind, data)
    assert_completed_turns(postgres, body, 3 if action == "approve" else 2)
    assert postgres.execute(
        "SELECT job_id FROM runtime.rt_ticket WHERE run_id=%s AND entry_id IS NOT NULL",
        (saved["queue_id"],),
    ).fetchall() == [(before[0],)]


@pytest.mark.runtime_db
def test_queued_read_waits_for_answer_registration_without_copying_dialogue(postgres, monkeypatch):
    body = request("일정 알려줘", agent_loop="7c")
    with local_client() as client:
        path = begin(client, body)
        question = wait_for_run(client, path, "waiting_clarification", timeout=10)["clarification"]
        choice = next(o for o in question["preview"]["options"] if "화요일" in o["label"])
        answer = {"question_id": question["question_id"], "option_id": choice["id"]}
        save = ResumeWrite.save

        async def rollback(self, cur):
            await save(self, cur)
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(ResumeWrite, "save", rollback)
            assert client.post(path + "/answer", json=answer).status_code == 503
        assert client.get(path).json()["clarification"] == question
        assert resume_snapshot(postgres, path.rsplit("/", 1)[1]) is None
        assert len(turns(postgres)) == 1
        assert client.post(path + "/answer", json=answer).status_code == 200
        assert "팀 회의" in wait_for_run(client, path, "completed", timeout=10)["message"]
    assert_completed_turns(postgres, body, 2)


@pytest.mark.runtime_db
def test_lost_queue_receipt_never_repeats_work(postgres, monkeypatch):
    direct = JobQueue.direct
    issued = []
    invoked = []

    async def lose(self, *args, **kwargs):
        issued.append(await direct(self, *args, **kwargs))
        raise Rejected(503, "SUBMIT_UNCONFIRMED")

    async def model(*args, **kwargs):
        invoked.append(1)
        raise AssertionError

    monkeypatch.setattr(JobQueue, "direct", lose)
    monkeypatch.setattr(DemoModel, "ainvoke", model)
    with local_client() as client:
        body = request()
        path = begin(client, body)
        failed = wait_for_run(client, path, "failed")
        assert "7a" in failed["message"] and begin(client, body) == path
    assert not invoked and len(issued) == 1
    assert len(turns(postgres)) == 1
