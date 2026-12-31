"""신규 접수·답변·결정 저장·도구 실행 도중에 서버를 강제 종료하고 같은 PostgreSQL로 복원한다."""

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import ToolMessage
from langgraph.store.postgres.aio import AsyncPostgresStore

from app.runtime import runs
from tools.memory_lab import db

from .crash_server import CANCEL_CUTS, kill_server, server, start_transfer, wait_for
from .run_helpers import call, script, use

pytestmark = [
    pytest.mark.runtime_db,
    pytest.mark.skipif(
        not (os.getenv(db.TEST_STATE) and os.getenv(db.TEST_URL)),
        reason="memory_lab db test로 만든 PostgreSQL 필요",
    ),
]


@pytest.fixture
def postgres():
    with db.connect(Path(os.environ[db.TEST_STATE]), os.environ[db.TEST_URL]) as connection:
        yield connection


def phone_app(pipe, calls, cut):
    from app.interaction import phone
    from app.playground import install_playground
    from tests.interaction.test_phone import FakeKat

    def record(event):
        with calls.open("a") as out:
            print(event, file=out)

    patch = pytest.MonkeyPatch()
    patch.setenv("KAT_API_KEY", "fake")
    patch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    patch.setenv("KAT_RESULT_SECRET", "z" * 40)
    patch.setattr(phone, "POLL_SECONDS", 0.02)
    fake = FakeKat()
    fake.dials = Mock(append=lambda body: record("dial"))
    fake.request_id = str(UUID(int=1))
    if not cut:
        fake.state = "COMPLETED"
    app = FastAPI()
    install_playground(app, shared=False)
    app.state.phone.client.transport = httpx.MockTransport(fake)
    dial = call("make_phone_call", phone_number="02-000-0000", objective="영업시간 문의")
    model = script([dial], "done") if cut else script("done")
    invoke = model.ainvoke

    async def observe(messages, *args, **kwargs):
        if isinstance(messages[-1], ToolMessage):
            result = json.loads(messages[-1].text)
            record("resume" if result["data"].get("summary") == "오후 6시까지" else "missing")
        return await invoke(messages, *args, **kwargs)

    model.ainvoke = observe
    use(patch, model, phone.phone_tool(app.state.phone))
    put = AsyncPostgresStore.aput

    async def pause(store, namespace, key, value, *args, **kwargs):
        report = namespace == phone.CALLS and value.get("report") is not None
        end = namespace == runs.RUNS and value.get("terminal") == "completed"
        if (report and cut == "before_report") or (end and cut == "before_end"):
            pipe.send(cut)
            await asyncio.Future()
        await put(store, namespace, key, value, *args, **kwargs)
        if (report and cut == "after_report") or (end and cut == "after_end"):
            pipe.send(cut)
            await asyncio.Future()
        if report:
            fake.state = "COMPLETED"

    patch.setattr(AsyncPostgresStore, "aput", pause)
    return app


@pytest.mark.parametrize("cut", ["before_report", "after_report", "before_end", "after_end"])
def test_phone_report_crash(postgres, tmp_path, cut):
    from tests.interaction.test_phone import decide_run, sample_report, wait_call

    calls = tmp_path / "phone.txt"
    with server(calls, cut, app_factory=phone_app) as (client, process, receiver):
        start = client.post("/runs", json={"mode": "mock", "message": "전화로 문의"}).json()
        path = "/runs/" + start["run_id"]
        approval = wait_for(client, path, "waiting_approval")["approval"]
        decide_run(client, path, approval, True).raise_for_status()
        phone_path = wait_call(client, approval)
        headers, body = sample_report(phone_path)
        with ThreadPoolExecutor(1) as pool:
            response = pool.submit(client.post, "/kat/result", headers=headers, json=body)
            assert receiver.poll(10) and receiver.recv() == cut
            if cut.endswith("_end"):
                response.result().raise_for_status()
            kill_server(process)
            if cut.endswith("_report"):
                with pytest.raises(httpx.TransportError):
                    response.result()

    (saved,) = postgres.execute(
        "SELECT value FROM runtime.store WHERE prefix = 'phone_calls' AND key = %s",
        (body["operationId"],),
    ).fetchone()
    assert saved["report"] == (None if cut == "before_report" else body)
    with server(calls, app_factory=phone_app) as (client, _, _):
        if cut == "before_report":
            with ThreadPoolExecutor(2) as pool:
                retries = [
                    pool.submit(client.post, "/kat/result", headers=headers, json=body)
                    for _ in range(2)
                ]
                for retry in retries:
                    retry.result().raise_for_status()
        if cut == "after_end":
            # 이미 종료를 확정한 실행은 재개하지 않고 정리한다.
            assert client.get(path).status_code == 404
        else:
            view = wait_for(client, path, "completed")
            assert view["task_id"] == start["task_id"] and view["message"] == "done"
        if cut == "after_report":
            # 첫 응답이 유실돼도 재전송을 기다리지 않고 기존 실행을 끝낸다.
            client.post("/kat/result", headers=headers, json=body).raise_for_status()
        assert client.get(phone_path).raise_for_status().json()["result"] == body
    assert calls.read_text().splitlines() == ["dial", "resume"]


@pytest.mark.parametrize("saved", [False, True])
def test_crash_after_answer_response(postgres, tmp_path, saved):
    calls = tmp_path / "calls.jsonl"
    cut = "answer_saved" if saved else "answer_failed"
    with server(calls, cut) as (client, process, _):
        body = {"message": "요일을 직접 입력해서 일정 알려줘", "mode": "mock"}
        start = client.post("/runs", json=body).raise_for_status().json()
        path = "/runs/" + start["run_id"]
        question = wait_for(client, path, "waiting_clarification")["clarification"]
        answer = {"question_id": question["question_id"], "text": "화요일"}
        response = client.post(path + "/answer", json=answer)
        assert response.status_code == (200 if saved else 503)
        kill_server(process)

    (record,) = postgres.execute(
        "SELECT value FROM runtime.store WHERE prefix = 'runs' AND key = %s", (start["run_id"],)
    ).fetchone()
    assert record["waiting"] == (not saved)
    assert record["clarification"]["status"] == ("answered" if saved else "pending")
    if saved:
        assert record["answer"]["text"] == "화요일"
    else:
        assert record["answer"] is None
    with server(calls, "answer_resume") as (client, _, _):
        if not saved:
            assert client.get(path).raise_for_status().json()["clarification"] == question
            assert client.post(path + "/answer", json=answer).status_code == 200
        assert client.post(path + "/answer", json=answer).status_code == 409
        result = wait_for(client, path, "completed")
        assert result["task_id"] == start["task_id"]
        assert [lookup["input"] for lookup in result["lookups"]] == [{"day": "화요일"}]
        assert result["summary"]["tool_calls"] == 1


def test_new_run_survives_crash_immediately_after_202(postgres, tmp_path):
    calls = tmp_path / "calls.jsonl"
    calls.touch()
    body = {"message": "보내 줘", "mode": "mock", "request_id": str(uuid4())}
    with server(calls, "accepted") as (client, process, _):
        response = client.post("/runs", json=body)
        assert response.status_code == 202
        kill_server(process)

    view = response.json()
    run_id = view["run_id"]
    records = (
        "SELECT key, value FROM runtime.store WHERE prefix = 'runs' AND value->>'request_id' = %s"
    )
    ((key, saved),) = postgres.execute(records, (body["request_id"],)).fetchall()
    assert key == run_id and saved["task"]["task_id"] == view["task_id"]
    assert not saved["waiting"] and not saved["approval"]
    assert calls.read_text() == ""

    with server(calls, "resume") as (client, _, _):
        path = f"/runs/{run_id}"
        pending = wait_for(client, path, "waiting_approval")["approval"]
        retry = client.post("/runs", json=body)
        assert retry.status_code == 202 and retry.json()["run_id"] == run_id
        assert retry.json()["approval"] == pending
        decision = {"approval_id": pending["approval_id"], "approve": True}
        assert client.post(path + "/decision", json=decision).status_code == 200
        wait_for(client, path, "completed")

    assert [json.loads(line) for line in calls.read_text().splitlines()] == [
        [pending["action"]["operation_id"], {"amount": 3, "memo": ""}]
    ]
    assert not postgres.execute(records, (body["request_id"],)).fetchall()


@pytest.mark.parametrize(
    "cut,approve",
    [
        pytest.param("before", True, id="before-approve"),
        pytest.param("before", False, id="before-reject"),
        pytest.param("after", True, id="after-approve"),
        pytest.param("after", False, id="after-reject"),
        pytest.param("in_tool", True, id="in-tool"),
        pytest.param("after_tool", True, id="after-tool"),
    ],
)
def test_decision_survives_crash(postgres, tmp_path, approve, cut):
    calls = tmp_path / "calls.jsonl"
    calls.touch()
    with server(calls, cut) as (client, process, receiver):
        run_id, path, pending = start_transfer(client)
        decision = {"approval_id": pending["approval_id"], "approve": approve}
        if approve:
            decision["edits"] = {"memo": "changed"}
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(client.post, path + "/decision", json=decision)
            assert receiver.poll(10) and receiver.recv() == cut
            # 저장을 기다리는 동안에도 중복 요청은 즉시 거절해야 한다.
            assert client.post(path + "/decision", json=decision).status_code == 409
            if cut != "before":
                assert request.result(timeout=10).status_code == 200
            kill_server(process)
            try:
                response = request.result(timeout=5)
            except (httpx.ReadError, httpx.RemoteProtocolError):
                response = None

    (saved,) = postgres.execute(
        "SELECT value FROM runtime.store WHERE prefix = 'runs' AND key = %s", (run_id,)
    ).fetchone()
    assert len(calls.read_text().splitlines()) == (1 if cut in {"in_tool", "after_tool"} else 0)
    assert saved["waiting"] == (cut == "before")
    expected = "approved" if approve else "rejected"
    assert saved["approval"]["status"] == ("pending" if cut == "before" else expected)
    with server(calls) as (client, _, _):
        current = pending
        if cut == "before":
            assert wait_for(client, path, "waiting_approval")["approval"] == pending
            assert calls.read_text() == ""
            assert client.post(path + "/decision", json=decision).status_code == 200
        elif approve and cut != "after_tool":
            current = wait_for(client, path, "waiting_approval")["approval"]
            assert current["approval_id"] != pending["approval_id"]
            assert current["status"] == "pending"
            assert current["action"] == saved["approval"]["action"]
            assert current["recovery_reason"] == (
                "unknown_outcome" if cut == "in_tool" else "unconfirmed_decision"
            )
            assert client.post(path + "/decision", json=decision).status_code == 409
            assert len(calls.read_text().splitlines()) == (1 if cut == "in_tool" else 0)
            # 전송 여부가 불확실하면 거절한다. 이전 시도의 결과는 미확인으로 남는다.
            again = {"approval_id": current["approval_id"], "approve": cut == "after"}
            assert client.post(path + "/decision", json=again).status_code == 200
            assert client.post(path + "/decision", json=again).status_code == 409
        ending = "partial_failed" if cut == "in_tool" else "completed"
        restored = wait_for(client, path, ending)
        if cut == "in_tool":
            assert "확인되지" in restored["message"]
        final = restored["approval"]
        assert final["status"] == ("rejected" if cut == "in_tool" else expected)
        assert final["approval_id"] == current["approval_id"]
        assert final["action"]["operation_id"] == pending["action"]["operation_id"]
        assert client.post(path + "/decision", json=decision).status_code == 409
        if approve:
            view = client.get(path).raise_for_status().json()
            (field,) = view["result_preview"]["fields"]
            assert field["outcome"] == ("unknown" if cut == "in_tool" else "succeeded")
            if cut == "after_tool":
                assert saved["trace"]["tool_calls"] == 0
                assert view["summary"]["tool_calls"] == field["call_index"] == 1
                # 결과 공개 후 복구 기록 정리가 끝나야 내 활동에 저장된다.
                deadline = time.monotonic() + 10
                while not (
                    items := client.get("/runs/activities").raise_for_status().json()["items"]
                ):
                    assert time.monotonic() < deadline, "복원한 실행의 활동 저장 시간 초과"
                    time.sleep(0.02)
                (item,) = items
                assert [a["outcome"] for a in item["actions"]] == ["succeeded"]

    sent = [json.loads(line) for line in calls.read_text().splitlines()]
    operation = pending["action"]["operation_id"]
    assert sent == ([[operation, {"amount": 3, "memo": "changed"}]] if approve else [])
    if cut == "before":
        assert response is None, (
            f"결정이 저장되기 전에 HTTP {response.status_code} 응답을 받았습니다."
        )
    else:
        assert response.json()["approval"] == saved["approval"]
        assert saved["approval"]["action"] == final["action"]


@pytest.mark.parametrize("cut", CANCEL_CUTS)
def test_cancel_survives_crash(postgres, tmp_path, cut):
    """종료 저장 전후, 정리 실패 후, 그래프와 실행 기록을 각각 삭제한 직후에 죽인다."""
    calls = tmp_path / "calls.jsonl"
    calls.touch()
    with server(calls, cut) as (client, process, receiver):
        run_id, path, pending = start_transfer(client)
        decision = {"approval_id": pending["approval_id"], "approve": True}
        assert client.post(path + "/decision", json=decision).status_code == 200
        assert receiver.poll(10) and receiver.recv() == cut
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(client.post, path + "/cancel")
            if cut == "cancel":
                assert request.result(timeout=10).raise_for_status().json()["status"] == "cancelled"
            else:
                assert receiver.poll(10) and receiver.recv() == "stopped"
                assert not request.done()
                # DB에 반영됐어도 저장 응답을 받기 전에는 종료를 공개하지 않는다.
                expected = "running" if cut in {"before_marker", "after_marker"} else "cancelled"
                assert client.get(path).raise_for_status().json()["status"] == expected
            kill_server(process)

    record = "SELECT value FROM runtime.store WHERE prefix = 'runs' AND key = %s"
    graph = "SELECT 1 FROM runtime.checkpoints WHERE thread_id = %s"
    saved = postgres.execute(record, (run_id,)).fetchone()
    assert bool(postgres.execute(graph, (run_id,)).fetchone()) == (
        cut not in {"after_graph_delete", "after_run_delete"}
    )
    if cut == "before_marker":
        assert saved[0]["approval"]["status"] == "approved"
        with server(calls) as (client, _, _):
            retry = wait_for(client, path, "waiting_approval")["approval"]
            assert retry["recovery_reason"] == "unconfirmed_decision"
            assert client.post(path + "/decision", json=decision).status_code == 409
            assert client.post(path + "/cancel").json()["status"] == "cancelled"
    elif cut == "after_run_delete":
        assert saved is None
    else:
        assert saved == ({"terminal": "cancelled"},)
    if cut == "cancel":
        # 정리에 두 번 더 실패해도 세 번째 기동까지 복원하거나 다시 보내지 않는다.
        for _ in range(2):
            with server(calls, "cleanup") as (client, _, _):
                assert client.get(path).status_code == 404
                assert postgres.execute(record, (run_id,)).fetchone() == saved
    with server(calls) as (client, _, _):
        assert client.get(path).status_code == 404
        assert client.post(path + "/decision", json=decision).status_code == 404
        assert not postgres.execute(record, (run_id,)).fetchone()
        assert not postgres.execute(graph, (run_id,)).fetchone()
    assert calls.read_text() == ""
