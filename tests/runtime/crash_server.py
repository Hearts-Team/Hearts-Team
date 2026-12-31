"""복구 시험 전용 서버를 별도 프로세스에서 실행하고 지정한 시점에 종료한다."""

import asyncio
import json
import multiprocessing
import os
import signal
import socket
from contextlib import contextmanager
from dataclasses import replace
from functools import cache
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import uvicorn
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore

from app.runtime import runs
from tools.memory_lab import db

from .run_helpers import Bank, call, script, use

CANCEL_CUTS = ["before_marker", "after_marker", "cancel", "after_graph_delete", "after_run_delete"]


def decision_app(pipe, calls, cut):
    from app.playground import app

    def record(action):
        # 재시작 전후의 호출을 합쳐 센다.
        with calls.open("a") as out:
            print(json.dumps([str(action.operation_id), action.arguments]), file=out)
        if cut == "in_tool":
            pipe.send(cut)

    bank = Bank()
    bank.sent = Mock(append=record)
    bank.block = cut == "in_tool"
    # 외부 요청을 보낸 뒤 응답을 잃으면 결과를 확인할 수 없는 도구다.
    spec = replace(bank.spec(recover=False), revise=lambda args, edits: args | edits)
    model = script([call(amount=3)], "done") if cut else script("done")
    if cut == "after_tool":
        invoke = model.ainvoke

        async def block_after_tool(*args, **kwargs):
            if invoke.await_count:
                # 두 번째 판단에 들어왔으므로 승인 도구의 결과가 이미 동기 저장됐다.
                pipe.send(cut)
                await asyncio.Future()
            return await invoke(*args, **kwargs)

        model.ainvoke = block_after_tool
    patch = pytest.MonkeyPatch()
    if cut not in {"answer_failed", "answer_saved", "answer_resume"}:
        use(patch, model, spec)
    if cut == "answer_failed":
        put = AsyncPostgresStore.aput

        async def fail_answer(store, namespace, key, value, *args, **kwargs):
            if namespace == runs.RUNS and value.get("answer"):
                raise TimeoutError
            await put(store, namespace, key, value, *args, **kwargs)

        patch.setattr(AsyncPostgresStore, "aput", fail_answer)
    if cut == "answer_saved":
        check = runs.Run._unsafe_checkpoint

        async def pause_after_answer(run):
            if run.answer:
                await asyncio.Future()
            return await check(run)

        patch.setattr(runs.Run, "_unsafe_checkpoint", pause_after_answer)
    if cut == "accepted":
        # 최초 저장 직후부터 모델과 도구를 멈추고 실제 HTTP 응답은 내보낸다.
        patch.setattr(runs.Run, "_unsafe_checkpoint", asyncio.Event().wait)
    if cut in {"cancel", "cleanup"}:
        patch.setattr(AsyncPostgresSaver, "adelete_thread", AsyncMock(side_effect=TimeoutError))
    if cut in {"before_marker", "after_marker"}:
        put = AsyncPostgresStore.aput

        async def pause_at_marker(store, namespace, key, value, *args, **kwargs):
            marker = namespace == runs.RUNS and "terminal" in value
            if marker and cut == "before_marker":
                pipe.send("stopped")
                await asyncio.Future()
            await put(store, namespace, key, value, *args, **kwargs)
            if marker and cut == "after_marker":
                pipe.send("stopped")
                await asyncio.Future()

        patch.setattr(AsyncPostgresStore, "aput", pause_at_marker)
    if cut in {"after_graph_delete", "after_run_delete"}:
        if cut == "after_graph_delete":
            target, method = AsyncPostgresSaver, "adelete_thread"
        else:
            target, method = AsyncPostgresStore, "adelete"
        delete = getattr(target, method)

        async def pause_after_delete(*args, **kwargs):
            await delete(*args, **kwargs)
            pipe.send("stopped")
            await asyncio.Future()

        patch.setattr(target, method, pause_after_delete)
    if cut in {"before", "after"} or cut in CANCEL_CUTS:
        # _execute는 저장 직후 체크포인트를 검사하고 나서 도구를 실행한다.
        method = "_save" if cut == "before" else "_unsafe_checkpoint"
        original = getattr(runs.Run, method)

        async def stop_at_decision(run, *args, **kwargs):
            if run.approval and run.approval.status in {"approved", "rejected"}:
                pipe.send(cut)
                await asyncio.Future()  # worker만 멈추고 HTTP 응답은 막지 않는다.
            return await original(run, *args, **kwargs)

        patch.setattr(runs.Run, method, stop_at_decision)
    return app


def serve(pipe, calls, cut, app_factory, url):
    """별도 프로세스에서 실제 승인 API와 시작 시 복원 경로를 사용한다."""
    os.environ.clear()
    os.environ["RUNTIME_DATABASE_URL"] = url
    app = app_factory(pipe, calls, cut)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        pipe.send(sock.getsockname()[1])
        uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])


@cache
def server_context():
    if "forkserver" not in multiprocessing.get_all_start_methods():
        return multiprocessing.get_context("spawn")

    ctx = multiprocessing.get_context("forkserver")
    # runs와 playground는 import 중에 transport가 PREVIEW_SOCKET_DIR를 읽어 미리 올리지 않는다.
    ctx.set_forkserver_preload(
        [
            "pytest",
            "uvicorn",
            "app.core.developer_keys",
            "app.runtime.checkpoint",
            "app.runtime.check_execution",
            "app.interaction.phone",
        ]
    )
    return ctx


@contextmanager
def server(calls, cut=None, *, app_factory=decision_app):
    ctx = server_context()
    # forkserver가 처음 물려받은 환경 대신 현재 worker의 DB를 전달한다.
    database = os.environ[db.TEST_URL]
    receiver, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(target=serve, args=(sender, calls, cut, app_factory, database))
    process.start()
    sender.close()
    try:
        assert receiver.poll(20), "서버 시작 시간 초과"
        url = f"http://127.0.0.1:{receiver.recv()}"
        with httpx.Client(base_url=url, trust_env=False, timeout=10) as client:
            yield client, process, receiver
    finally:
        receiver.close()
        if process.is_alive():
            process.terminate()
            process.join(5)
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()


def kill_server(process):
    process.kill()
    process.join(5)
    assert process.exitcode == -signal.SIGKILL


def wait_for(client, path, status):
    from .api_helpers import wait_for_run

    return wait_for_run(client, path, status, timeout=10, interval=0.02)


def start_transfer(client):
    response = client.post("/runs", json={"message": "보내 줘", "mode": "mock"})
    run_id = response.raise_for_status().json()["run_id"]
    path = f"/runs/{run_id}"
    return run_id, path, wait_for(client, path, "waiting_approval")["approval"]
