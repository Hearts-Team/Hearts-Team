"""Playground 7a 큐 핵심 흐름, 읽기 영수증과 공유 PostgreSQL 픽스처."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from psycopg.rows import dict_row

from app.core.key_usage import UsageLedger
from app.core.quota import QuotaManager
from app.developer_openapi import SCHEMA_PATH
from app.playground import scope_for
from app.runtime import demo, queued_turn, runs
from app.runtime.demo import DemoModel
from app.runtime.queue.commands import Registry, Rejected
from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.receipts import Intake
from app.runtime.queued_turn import _Jobs, erase_turns
from app.runtime.resume_turn import ResumeWrite
from tools.memory_lab import db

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
from .queue.helpers import clear
from .run_helpers import DATABASE, Bank, call, question, script, use
from .test_playground_websocket import connect, result, snapshot

QUEUE = "/runs/queue"

QUEUE = "/runs/queue"
PREPARE = QUEUE + "/prepare"

PREPARE = QUEUE + "/prepare"
SUBMIT = QUEUE + "/submit"

SUBMIT = QUEUE + "/submit"
READ = {"message": "월요일 일정", "mode": "mock", "runtime": "7a", "agent_loop": "7c"}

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

ANDROID = {"X-Hearts-Platform": "android"}
ANDROID_ALL = "HEARTS_ANDROID_7A_ALL"

ANDROID_ALL = "HEARTS_ANDROID_7A_ALL"
ANDROID_7B = "HEARTS_ANDROID_7B_USER_ID"

ANDROID_7B = "HEARTS_ANDROID_7B_USER_ID"
ANDROID_SOCKET = f"wss://{HOST}/api/runs/ws"

ANDROID_SOCKET = f"wss://{HOST}/api/runs/ws"
ANDROID_7C_ALL = "HEARTS_ANDROID_7C_ALL"

ANDROID_7C_ALL = "HEARTS_ANDROID_7C_ALL"
ANDROID_7C = "HEARTS_ANDROID_7C_USER_ID"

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
