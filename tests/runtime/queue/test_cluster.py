"""각 API의 lifespan과 원 실행부의 실제 Unix 소켓을 분리해 검사한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from anyio.from_thread import start_blocking_portal
from psycopg_pool import AsyncConnectionPool, PoolClosed
from starlette.websockets import WebSocketDisconnect

from app.core.config import LUNA_MODEL_ID
from app.core.developer_keys import keys
from app.main import create_app
from app.playground import scope_for
from app.runtime import frontend
from app.runtime.demo import DemoModel
from app.runtime.peer import PeerJobs, PeerPool
from app.runtime.queue.commands import Done, Rejected
from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.pool import WorkerPool

from ..api_helpers import expire_keys, issue, login, shared_client, stream_result, wait_for_run, web
from ..openai_helpers import call as model_call
from ..openai_helpers import message, response
from ..run_helpers import DATABASE, until
from ..test_playground_queue import (
    ANDROID,
    ANDROID_7B,
    ANDROID_7C_ALL,
    ANDROID_ALL,
    ANDROID_SOCKET,
    QUEUE,
    android_request,
    assert_completed_turns,
    assert_resumed_once,
    begin,
    pending_input,
    request,
    turns,
)
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from ..test_playground_websocket import SESSION, SHARED, connect, result, snapshot, unsubscribe
from ..test_playground_ws_commands import command, expect, session, status
from .helpers import database
from .test_drain import submit
from .test_resources import activate, actor

pytestmark = pytest.mark.runtime_db


@pytest.fixture
def owner(postgres, proxy, engine, monkeypatch, gateway_api, budget_path):
    with TemporaryDirectory(dir="/tmp") as directory, start_blocking_portal() as portal:
        monkeypatch.setenv("HEARTS_RUNTIME_DIR", directory)
        monkeypatch.setenv("HEARTS_RUNTIME_ROLE", "owner")
        monkeypatch.setenv(ANDROID_ALL, "1")
        monkeypatch.setenv(ANDROID_7C_ALL, "1")
        monkeypatch.setenv(ANDROID_7B, str(scope_for("api", "dev1").user_id))
        app = create_app()
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                uds=str(Path(directory) / "owner.sock"),
                ws="websockets-sansio",
                proxy_headers=False,
                lifespan="on",
                access_log=False,
                log_config=None,
            )
        )
        future = portal.start_task_soon(server.serve)

        async def wait_for_start():
            async with asyncio.timeout(25):
                while not server.started and not future.done():
                    await asyncio.sleep(0.01)

        try:
            portal.call(wait_for_start)
            assert server.started
            monkeypatch.setenv("HEARTS_RUNTIME_ROLE", "api")
            yield portal, app.state.cluster, server.lifespan.state["runs"]
        finally:
            server.should_exit = True
            future.result(timeout=45)


@asynccontextmanager
async def dispatcher(directory):
    async with (
        AsyncConnectionPool(
            DATABASE, min_size=1, max_size=3, open=False, kwargs={"autocommit": True}
        ) as pool,
        asyncio.TaskGroup() as group,
    ):
        workers = PeerPool(PeerJobs(pool, directory), poll_seconds=0.1)
        group.create_task(workers.run())
        try:
            await asyncio.wait_for(workers.ready.wait(), 10)
            yield workers
        finally:
            workers.stop()


def wait_for_turn_end(portal, runs, run_id):
    # 구독 종료와 로그아웃만 검사할 때는 첫 턴 정산의 마지막 변경 알림과 겹치지 않게 한다.
    portal.call(until, lambda: runs[UUID(run_id)].worker.done())


@pytest.mark.parametrize("action", ["answer", "approve", "reject"])
def test_api_replacement_and_worker_drain_keep_one_decision(
    owner, postgres, proxy, monkeypatch, action
):
    portal, cluster, runs = owner
    body = request("가상 요청")
    with shared_client(proxy) as second:
        assert "runs" not in second.app_state
        with shared_client(proxy) as first, monkeypatch.context() as patch:
            first.headers.update(SESSION)
            login(first, issue(first))
            # 첫 턴은 추가 배정기에 맡기고, 후속 턴은 원 배정기에 맡긴다.
            patch.setattr(cluster.turns._jobs, "candidates", AsyncMock(return_value=[]))
            with portal.wrap_async_context_manager(dispatcher(cluster.directory)) as peer:
                path, url, data, model, bank = pending_input(first, body, monkeypatch, action)
                assert second.get(path).status_code == 401
                second.cookies.update(first.cookies)
                second.headers.update(SESSION)
                assert begin(second, body) == path
                assert second.post(QUEUE, json=body | {"message": "다른 입력"}).status_code == 409
                assert second.get(path, headers=web("dev2")).status_code == 404
                view = second.get(path).raise_for_status().json()
                assert view["runtime"] == "7a"
                run_id = view["run_id"]
                wait_for_turn_end(portal, runs, run_id)
                with connect(first, SHARED, SESSION) as socket:
                    ids, view_id = snapshot(socket, run_id, view["status"])
                    unsubscribe(socket, ids)
                assert not bank.sent and model.ainvoke.await_count == 1
        assert_completed_turns(postgres, body, 1)
        assert postgres.execute(
            "SELECT status FROM runtime.rt_instance WHERE instance_id=%s", (peer.instance_id,)
        ).fetchone() == ("stopped",)
        assert UUID(run_id) in runs
        with connect(second, SHARED, SESSION) as socket, shared_client(proxy) as replacement:
            cursor = {"run_id": run_id, "view_id": view_id, "seq": 0}
            ids, fresh = snapshot(socket, run_id, view["status"], after=cursor)
            assert fresh != view_id
            replacement.cookies.update(second.cookies)
            replacement.headers.update(SESSION)
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = [
                    pool.submit(client.post, url, json=data) for client in (second, replacement)
                ]
                assert sorted(reply.result().status_code for reply in replies) == [200, 409]
            result(socket, ids, "completed")
            final = wait_for_run(replacement, path, "completed", timeout=10)
            assert final["message"] == "처리 완료"
            assert second.get(path + "/timeline?after=0").json()["view"] == final
            assert stream_result(second.get(path + "/events").text) == final
        assert_resumed_once(model, bank, action, data)
        portal.call(until, lambda: all(row["released"] for row in turns(postgres)))
        assert_completed_turns(postgres, body, 2)
        assert postgres.execute(
            "SELECT instance_id FROM runtime.rt_ticket ORDER BY dispatch"
        ).fetchall() == [(peer.instance_id,), (cluster.turns._workers.instance_id,)]


def test_logout_expiry_and_cancellation_across_connections(
    owner, postgres, proxy, engine, monkeypatch
):
    portal, cluster, runs = owner
    monkeypatch.setattr(frontend, "_LIMITS", httpx.Limits(max_connections=1))
    with shared_client(proxy) as first, shared_client(proxy) as second:
        key = issue(first)
        login(first, key)
        second.cookies.update(first.cookies)
        first.headers.update(SESSION)
        path = begin(first, request("일정 알려줘"))
        view = wait_for_run(second, path, "waiting_clarification", timeout=10)
        run_id = view["run_id"]
        wait_for_turn_end(portal, runs, run_id)
        with connect(first, SHARED, SESSION) as socket:
            snapshot(socket, run_id, view["status"])
            assert second.post("/logout", headers=SESSION).status_code == 204
            portal.call(runs[UUID(run_id)].changed.set)
            assert socket.receive()["type"] == "websocket.close"
        assert first.post(path + "/cancel").status_code == 401
        with pytest.raises(WebSocketDisconnect), connect(first, SHARED, SESSION):
            pytest.fail("로그아웃 후 구독이 열렸습니다.")
        login(second, key)
        first.cookies.update(second.cookies)
        with connect(first, SHARED, SESSION) as socket:
            ids, _ = snapshot(socket, run_id, view["status"])
            with second.stream("GET", path + "/events") as events:
                assert events.status_code == 200
                assert second.get("/health").status_code == 200
                assert second.post(path + "/cancel", headers=SESSION).status_code == 200
                result(socket, ids, "cancelled")
                assert stream_result(events.read().decode())["status"] == "cancelled"
        assert first.get(path).json()["status"] == "cancelled"
        assert len(turns(postgres)) == 1
        expire_keys(engine, keys.c.owner == "dev1")
        assert first.get(path).status_code == second.get(path).status_code == 401
        portal.call(cluster.connection.close)
        assert first.get("/health").status_code == second.get("/health").status_code == 503
        assert second.post(QUEUE, headers=SESSION, json=request()).status_code == 503
        assert len(turns(postgres)) == 1


def test_owner_retires_unreferenced_turn_after_receipt_loss(owner, postgres, proxy, monkeypatch):
    portal, cluster, _ = owner
    original = JobQueue.direct
    receipts = []
    model = AsyncMock(side_effect=AssertionError)

    async def lose(self, *args, **kwargs):
        receipts.append(await original(self, *args, **kwargs))
        raise Rejected(503, "SUBMIT_UNCONFIRMED")

    monkeypatch.setattr(DemoModel, "ainvoke", model)
    with shared_client(proxy) as client:
        client.headers.update(web())
        body = request()
        with monkeypatch.context() as patch:
            patch.setattr(JobQueue, "direct", lose)
            patch.setattr(cluster.turns._jobs, "candidates", AsyncMock(return_value=[]))
            path = begin(client, body)
            wait_for_run(client, path, "failed", timeout=10)
        assert begin(client, body) == path and len(receipts) == 1
        portal.call(until, lambda: turns(postgres)[0]["released"])
        (row,) = turns(postgres)
        assert row["state"] == "ended" and not row["entry_id"]
        assert row["task_id"] == receipts[0].task_id
        model.assert_not_awaited()


def test_websocket_answer_reconnects_to_its_receipt_on_another_api(
    owner, postgres, proxy, monkeypatch
):
    portal, _, runs = owner
    body = request("가상 요청")
    with shared_client(proxy) as first, shared_client(proxy) as second:
        first.headers.update(web())
        second.headers.update(web())
        path, url, data, model, bank = pending_input(first, body, monkeypatch, "answer")
        waiting = second.get(path).raise_for_status().json()
        answer = command("answer", **data)
        wait_for_turn_end(portal, runs, waiting["run_id"])
        with connect(first, SHARED, web()) as socket:
            unsubscribe(socket, session(socket, waiting, details=True))
        with connect(second, SHARED, web()) as socket:
            ids = session(socket, waiting)
            expect(socket, ids, answer, "accepted")
            assert first.post(url, json=data).status_code == 409
            result(socket, ids, "completed")
        final = wait_for_run(first, path, "completed", timeout=10)
        with connect(first, SHARED, web()) as socket:
            ids = session(socket, final)
            expect(socket, ids, status(answer), "accepted")
            expect(socket, ids, answer, "accepted")
            socket.send_json({"type": "applied", **ids, "seq": 0})
            assert socket.receive()["type"] == "websocket.close"
        assert_resumed_once(model, bank, "answer", data)
        portal.call(until, lambda: all(row["released"] for row in turns(postgres)))
        assert_completed_turns(postgres, body, 2)


def test_android_handshake_keeps_key_and_platform_checks(owner, proxy, gateway_api, postgres):
    portal, _, _ = owner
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
    with shared_client(proxy) as first, shared_client(proxy) as second:
        key = {"X-API-Key": issue(first)["api_key"]}
        auth = ANDROID | key
        for bad in (
            key,
            ANDROID | key | SESSION,
            ANDROID | {"X-API-Key": issue(first, "dev2")["api_key"]},
        ):
            with pytest.raises(WebSocketDisconnect), connect(second, ANDROID_SOCKET, bad):
                pytest.fail("대상이 아닌 구독이 열렸습니다.")
        run_id = (
            first.post("/api/runs", headers=auth, json=body).raise_for_status().json()["run_id"]
        )
        path = "/api/runs/" + run_id
        view = wait_for_run(second, path, "waiting_clarification", headers=auth, timeout=10)
        assert view["runtime"] == "7a" and view["llm_gateway"] == "auto"
        assert view["decision_policy"] == "7c"
        other = ANDROID | {"X-API-Key": issue(second)["api_key"]}
        assert second.get(path + "/timeline", headers=other).status_code == 404
        with connect(second, ANDROID_SOCKET, auth) as socket:
            assert socket.receive_json()["features"] == ["android.timeline"]
            ids = {"run_id": run_id, "sub_id": str(uuid4())}
            socket.send_json({"type": "subscribe", **ids})
            assert socket.receive_json()["view"] == {"status": "waiting_clarification"}
            socket.send_json({"type": "applied", **ids, "seq": 0})
            data = {"question_id": view["clarification"]["question_id"], "text": "화요일"}
            assert first.post(path + "/answer", headers=auth, json=data).status_code == 200
            result(socket, ids, "completed")
        assert second.post("/api/runs", headers=auth, json=body).json()["run_id"] == run_id
        assert len(sent) == 2
        portal.call(until, lambda: all(row["released"] for row in turns(postgres)))
        assert_completed_turns(postgres, body, 2)


def test_missing_database_or_owner_never_falls_back(proxy, monkeypatch):
    with TemporaryDirectory(dir="/tmp") as directory:
        monkeypatch.setenv("HEARTS_RUNTIME_DIR", directory)
        monkeypatch.setenv("HEARTS_RUNTIME_ROLE", "owner")
        monkeypatch.delenv("RUNTIME_DATABASE_URL", raising=False)
        with pytest.raises(RuntimeError, match="PostgreSQL"):
            create_app()
        monkeypatch.setenv("RUNTIME_DATABASE_URL", "postgresql://unused")
        with pytest.raises(RuntimeError, match="로그인 DB"):
            create_app()
        monkeypatch.setenv("HEARTS_RUNTIME_ROLE", "api")
        with pytest.raises(httpx.ConnectError), shared_client(proxy):
            pytest.fail("원 실행부 없이 API가 열렸습니다.")


def test_stop_while_waiting_for_owner_leaves_new_turn_for_next_instance(reopen):
    async def check():
        started, resume = asyncio.Event(), asyncio.Event()
        async with database(reopen) as (a, b):
            ready = await submit(b, actor())

            async def delayed():
                started.set()
                await resume.wait()
                return [ready.run_id]

            a.candidates = delayed
            workers = WorkerPool(a)
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                group.create_task(workers.run())
                await started.wait()
                workers.stop()
                resume.set()
            async with b.transaction() as cur:
                await cur.execute("SELECT count(*) AS n FROM runtime.rt_ticket")
                assert (await cur.fetchone())["n"] == 0
            other = await activate(b)
            assert (await b.claim(other, 0, uuid4())).run_id == ready.run_id

    asyncio.run(check())


def test_unconfirmed_turn_and_disconnected_dispatcher_do_not_take_another_slot(reopen):
    async def check():
        async with (
            database(reopen) as (a, _),
            AsyncConnectionPool(
                DATABASE,
                min_size=1,
                max_size=2,
                open=False,
                kwargs={"autocommit": True},
            ) as pool,
        ):
            b = JobQueue(pool, a.registry)
            first, second = await activate(a), await activate(b)
            held = await submit(a, actor())
            ready = await submit(b, actor())
            assert not await a.claim(first, 0, uuid4(), eligible=[])
            stranded = await b.claim(second, 0, uuid4(), eligible=[held.run_id])
            assert stranded.run_id == held.run_id
            ticket = await a.claim(first, 0, uuid4(), eligible=[ready.run_id])
            assert ticket.run_id == ready.run_id
            assert await a.enter(ticket, uuid4())
            await pool.close()
            with pytest.raises(PoolClosed):
                await b.claim(second, 1, uuid4())
            assert await a.renew(ticket)
            await a.settle(ticket, Done(result_id=uuid4()))
            assert await a.release(ticket)
            assert not await a.released(stranded)
            assert not await a.claim(first, 1, uuid4(), eligible=[held.run_id])
            pending = await submit(a, actor())
            assert (
                await a.claim(first, 1, uuid4(), eligible=[pending.run_id])
            ).run_id == pending.run_id

    asyncio.run(check())
