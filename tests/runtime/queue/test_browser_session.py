"""실제 7a와 Unix 소켓을 사용한다. 모델 응답과 웹 화면만 대체한다."""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.interaction.computer_use import transport
from app.runtime.browser_session import BrowserService
from app.runtime.queue.commands import Registry
from app.runtime.queued_turn import _Jobs
from tests.interaction.computer_use.test_read_loop import DOCUMENT, page

from ..api_helpers import local_client, stream_result, wait_for_run
from ..openai_helpers import call, message, response
from ..test_playground_queue import QUEUE, assert_completed_turns, begin, request
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from ..test_playground_tools import TITLE, plan

pytestmark = pytest.mark.runtime_db


@contextmanager
def browser(monkeypatch, serve, *, client_factory=local_client):
    monkeypatch.setenv("HEARTS_BROWSER", "1")
    monkeypatch.setattr(transport, "start_egress", AsyncMock(return_value=None))
    with TemporaryDirectory(dir="/tmp") as tmp:
        monkeypatch.setattr(transport, "SOCKET_DIR", Path(tmp))
        with client_factory() as client:
            server = client.portal.call(asyncio.start_unix_server, serve, Path(tmp) / "worker.sock")
            try:
                yield client
            finally:
                client.portal.call(server.close)
                client.portal.call(server.wait_closed)


class Engine:
    def __init__(self, fault=None):
        self.actions = []
        self.closed = []
        self.started = Event()
        self.drop = asyncio.Event()
        self.fault = fault

    async def __call__(self, reader, writer):
        async def reply(frame):
            writer.write(json.dumps(frame).encode() + b"\n")
            await writer.drain()

        try:
            hello = json.loads(await reader.readline())
            receipt = hello["session"]
            await reply({"ready": receipt})
            action = json.loads(await reader.readline())
            self.actions.append((hello, action))
            self.started.set()
            if self.fault == "crash":
                await self.drop.wait()
                return
            if self.fault == "loading":
                await reply(
                    {
                        "session": receipt,
                        "seq": 1,
                        "observation": page(DOCUMENT) | {"state": "loading"},
                    }
                )
                action = json.loads(await reader.readline())
                self.actions.append((hello, action))
            if self.fault != "cancel":
                await reply(
                    {
                        "session": str(uuid4()) if self.fault == "other" else receipt,
                        "seq": 2 if self.fault in ("sequence", "loading") else 1,
                        "observation": page(DOCUMENT) | {"links": [], "at_end": True},
                    }
                )
            close = json.loads(await reader.readline())
            if close == {"close": receipt}:
                self.closed.append(receipt)
                if self.fault != "disconnect":
                    await reply({"cleaned": receipt, "proof": str(uuid4())})
        finally:
            writer.close()


def submitted(replies, *, tools=False):
    body = request(TITLE, mode="openai", browser_route="14-8-1")
    if tools:
        body["agent_loop"] = "7c-tools"
        replies.append(response(call("ReadPlan", **plan(body, "문서 제목"))))
    else:
        replies.extend(
            [response(call("browser_use", target=DOCUMENT)), response(message("조회 종료"))]
        )
    return body


def evidence(postgres):
    return postgres.execute(
        """SELECT f.envelope, p.receipt_id, p.result, f.consumed, f.cancelled,
        f.stopped_by, i.event_id FROM runtime.rt_feature f
        JOIN runtime.rt_feature_reply p USING(command_id)
        LEFT JOIN runtime.rt_feature_inbox i USING(command_id)"""
    ).fetchall()


@pytest.mark.parametrize("tools", [False, True])
def test_one_command_one_session_and_cleanup_before_result(
    postgres, gateway_api, monkeypatch, tools
):
    engine = Engine()
    sent, replies = gateway_api
    body = submitted(replies, tools=tools)
    with browser(monkeypatch, engine) as client:
        assert client.get("/config").json()["browser_sessions"]
        path = begin(client, body)
        view = wait_for_run(client, path, "completed", timeout=10)
        assert view["browser_route"] == "14-8-1"
        assert begin(client, body) == path
        assert client.post(QUEUE, json=body | {"browser_route": None}).status_code == 409
        events = client.get(path + "/events").text
        assert stream_result(events) == view and "private-frame" not in events
        if tools:
            assert "Installation" in view["message"]
        else:
            assert "private-body" in str(sent[-1])
    assert_completed_turns(postgres, body, 1)
    [(cmd, receipt, result, consumed, cancelled, stopped, event)] = evidence(postgres)
    assert consumed and not cancelled and not stopped and event
    assert cmd["request"]["role"] == "browser"
    assert DOCUMENT not in str(cmd) and "private-" not in str((cmd, result))
    assert result["receipt_id"] == str(receipt) and UUID(result["cleaned"]) and result["steps"] == 1
    assert engine.actions == [
        (
            {"session": str(receipt), "version": 1},
            {"session": str(receipt), "seq": 1, "command": {"action": "open", "url": DOCUMENT}},
        )
    ]
    assert engine.closed == [str(receipt)]


@pytest.mark.parametrize("fault", ["cancel", "other", "sequence", "disconnect"])
def test_failed_session_cannot_publish_or_repeat(postgres, gateway_api, monkeypatch, fault):
    engine = Engine(fault)
    sent, replies = gateway_api
    body = submitted(replies)
    if fault == "disconnect":
        replies.insert(
            1, response(call("browser_use", target=DOCUMENT) | {"call_id": "call_2", "id": "fc_2"})
        )
    with browser(monkeypatch, engine) as client:
        path = begin(client, body)
        assert engine.started.wait(5)
        if fault == "cancel":
            assert client.post(path + "/cancel").status_code == 200
            wait_for_run(client, path, "cancelled")
        else:
            wait_for_run(client, path, "partial_failed", timeout=10)
        assert begin(client, body) == path
    [(_, receipt, result, consumed, cancelled, stopped, event)] = evidence(postgres)
    assert cancelled and not consumed and not result and not event
    assert bool(stopped) == (fault != "disconnect")
    assert not any("private-body" in str(payload) for payload in sent)
    assert len(engine.actions) == 1 and engine.closed == [str(receipt)]


def test_browser_keeps_route_after_a_question_and_restart(postgres, gateway_api, monkeypatch):
    engine = Engine("loading")
    _, replies = gateway_api
    replies.append(
        response(
            call("ask_user", question="어느 문서인가요?", options=[])
            | {"call_id": "call_q", "id": "fc_q"}
        )
    )
    body = submitted(replies)
    with browser(monkeypatch, engine) as client:
        path = begin(client, body)
        question = wait_for_run(client, path, "waiting_clarification", timeout=10)["clarification"]
    assert not engine.actions
    with browser(monkeypatch, engine) as client:
        view = client.get(path).raise_for_status().json()
        assert view["browser_route"] == "14-8-1" and view["clarification"] == question
        answer = {"question_id": question["question_id"], "text": DOCUMENT}
        assert client.post(path + "/answer", json=answer).status_code == 200
        wait_for_run(client, path, "completed", timeout=10)
    assert_completed_turns(postgres, body, 2)
    [(_, receipt, result, consumed, _, _, _)] = evidence(postgres)
    assert consumed and result["steps"] == 2
    assert [action["seq"] for _, action in engine.actions] == [1, 2]
    assert engine.actions[1][1] == {
        "session": str(receipt),
        "seq": 2,
        "command": {"action": "wait"},
    }
    assert engine.closed == [str(receipt)]


def test_result_does_not_publish_the_last_browser_frame(postgres, gateway_api, monkeypatch):
    publishing, resume = Event(), asyncio.Event()

    async def delay(*args):
        publishing.set()
        await asyncio.wait_for(resume.wait(), timeout=10)

    with browser(monkeypatch, Engine()) as client:
        monkeypatch.setattr(client.app_state["storage"].activities, "record", delay)
        path = begin(client, submitted(gateway_api[1]))
        try:
            assert publishing.wait(5)
            view = client.get(path + "?after=0").raise_for_status().json()
            assert view["status"] == "completed" and view["frame"] == 1 and view["jpeg"] is None
        finally:
            client.portal.call(resume.set)


def test_missing_socket_never_starts_a_session(postgres, gateway_api, monkeypatch):
    with browser(monkeypatch, Engine()) as client:
        monkeypatch.setattr(transport, "SOCKET_DIR", transport.SOCKET_DIR / "missing")
        path = begin(client, submitted(gateway_api[1]))
        wait_for_run(client, path, "partial_failed", timeout=10)
    [(_, _, result, consumed, cancelled, stopped, event)] = evidence(postgres)
    assert cancelled and not (result or consumed or stopped or event)
    assert postgres.execute("SELECT started_at FROM runtime.rt_feature_reply").fetchone()[0] is None


def test_invalid_target_can_be_corrected_before_the_first_send(postgres, gateway_api, monkeypatch):
    engine = Engine()
    _, replies = gateway_api
    replies.append(
        response(
            call("browser_use", target="http://example.com/")
            | {"call_id": "call_bad", "id": "fc_bad"}
        )
    )
    body = submitted(replies)
    with browser(monkeypatch, engine) as client:
        path = begin(client, body)
        stream_result(client.get(path + "/events").text)
    [(_, receipt, result, consumed, _, _, _)] = evidence(postgres)
    assert consumed and result["steps"] == 1
    assert len(engine.actions) == 1 and engine.closed == [str(receipt)]
    assert engine.actions[0][1]["command"] == {"action": "open", "url": DOCUMENT}


def test_cancel_after_start_commit_before_first_byte(postgres, gateway_api, monkeypatch, reopen):
    committed, disconnected = Event(), Event()
    received = []
    start = BrowserService.start

    async def pause(*args):
        assert await start(*args)
        committed.set()
        await asyncio.Event().wait()

    async def server(reader, writer):
        received.append(await reader.read())
        writer.close()
        disconnected.set()

    monkeypatch.setattr(BrowserService, "start", pause)
    with browser(monkeypatch, server) as client:
        path = begin(client, submitted(gateway_api[1]))
        assert committed.wait(5)
        assert client.post(path + "/cancel").status_code == 200
        wait_for_run(client, path, "cancelled")
        assert disconnected.wait(5) and received == [b""]
    [(cmd, _, result, consumed, cancelled, stopped, event)] = evidence(postgres)
    assert cancelled and not (result or consumed or event)
    assert str(stopped) == cmd["key"]["reservation_id"]

    async def prune():
        async with reopen() as storage:
            async with storage.store.conn.connection() as conn, conn.transaction():
                await conn.execute(
                    "UPDATE runtime.rt_run SET ended_at=clock_timestamp()-interval '1 day' WHERE state='ended'"
                )
            await _Jobs(storage.store.conn, Registry()).prune_turns()

    asyncio.run(prune())
    assert not evidence(postgres)


def test_browser_route_cannot_fall_back_to_legacy_or_mock(postgres, gateway_api, monkeypatch):
    monkeypatch.delenv("HEARTS_BROWSER", raising=False)
    body = request(TITLE, mode="openai", browser_route="14-8-1")
    with local_client() as client:
        assert not client.get("/config").json()["browser_sessions"]
        assert client.post(QUEUE, json=body).status_code == 503
        for unsupported in ({"mode": "mock"}, {"browser_route": "wrong"}, {"agent_loop": "7c"}):
            assert client.post(QUEUE, json=body | unsupported).status_code == 422
    assert not gateway_api[0]
