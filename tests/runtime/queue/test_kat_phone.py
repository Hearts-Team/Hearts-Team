"""7a 실제 전화 경로를 공용 PostgreSQL 시험 규칙과 가상 KAT 전송으로 확인한다."""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.worker import active_turn
from app.interaction import phone
from app.playground import install_playground
from app.runtime.kat_phone import KatLines
from app.runtime.queued_turn import erase_turns
from tests.interaction.test_phone import FakeKat, sample_report

from ..api_helpers import HOST, create_app, issue, login, wait_for_run
from ..openai_helpers import call, message, response
from ..test_playground_queue import QUEUE, assert_completed_turns, begin, request
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres

pytestmark = pytest.mark.runtime_db
PATH = QUEUE + "/phone-kat"
MOCK = QUEUE + "/phone"
ROUTE = "14-8-2-kat"
SPEC = {"phone_number": "01000000000", "objective": "가상 매장 문의"}
YES = {"approve": True}


@pytest.fixture
def kat(postgres, monkeypatch, reopen):
    # 다른 시험의 통화와 일일 횟수를 읽지 않는다. 재시작 전후에는 같은 저장소를 쓴다.
    namespace = uuid4().hex
    monkeypatch.setattr(phone, "CALLS", (namespace,))
    monkeypatch.setattr(phone, "DIALS", namespace + "_dials")
    monkeypatch.setenv("KAT_API_KEY", "fake")
    monkeypatch.setenv("KAT_RESULT_URL", "https://example.org/kat/result")
    monkeypatch.setenv("KAT_RESULT_SECRET", "z" * 40)
    fake = FakeKat()
    yield fake

    async def cleanup():
        async with reopen() as storage, storage.store.conn.connection() as conn:
            await conn.execute("DELETE FROM runtime.store WHERE prefix LIKE %s", (namespace + "%",))

    asyncio.run(cleanup())


def server(kat):
    app = FastAPI()
    install_playground(app, shared=False)
    app.state.phone.client.transport = httpx.MockTransport(kat)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234))


def draft(client, path=PATH, **kwargs):
    view = client.post(path, json=SPEC, **kwargs).raise_for_status().json()
    assert view["approval"] == "pending"
    if path == PATH:
        assert view["phone_route"] == ROUTE
    return path + "/" + view["id"]


def lines(postgres):
    return postgres.execute("""SELECT r.claim_id,r.operation_id,k.entered_at,r.proof_id,r.closed_at
    FROM runtime.rt_resource r JOIN runtime.rt_kat_line k USING(call_id) ORDER BY k.entered_at""").fetchall()


def test_real_approval_is_once_and_report_does_not_close_the_line(postgres, kat):
    with server(kat) as c:
        assert c.get("/config").json()["kat_phone"]
        refused = draft(c)
        assert c.post(refused + "/decision", json={"approve": False}).json()["status"] == "REJECTED"
        assert c.post(refused + "/decision", json=YES).status_code == 409
        expired = draft(c)
        pending = c.app.state.phone.calls[UUID(expired.split("/")[-1])]
        pending.approval = pending.approval.model_copy(
            update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
        )
        assert c.post(expired + "/decision", json=YES).status_code == 409
        path = draft(c)
        key = path.split("/")[-1]
        for base in ("/phone-calls", MOCK):
            assert c.post(base + "/" + key + "/decision", json=YES).status_code == 404
        assert (
            c.post(
                path + "/decision", json=YES | {"edits": {"phone_number": "01000000001"}}
            ).status_code
            == 422
        )
        assert not kat.events
        edits = {"objective": "수정한 문의", "conditions": "문의만", "restrictions": "예약 금지"}
        with ThreadPoolExecutor(2) as pool:
            replies = list(
                pool.map(
                    lambda _: c.post(path + "/decision", json=YES | {"edits": edits}), range(2)
                )
            )
        assert sorted(r.status_code for r in replies) == [200, 409]
        (dial,) = kat.dials
        assert dial["inputs"] == edits | {"operationId": key}
        assert dial["destination"] == SPEC["phone_number"] and dial["record"] is False
        ((claim, operation, entered, proof, closed),) = lines(postgres)
        assert claim is None and operation == UUID(key) and entered and not proof and not closed
        headers, body = sample_report(path)
        assert c.post("/kat/result", headers=headers, json=body).json() == {"ok": True}
        assert not c.get(path).json()["result"] and not lines(postgres)[0][-1]
        assert c.post(draft(c, MOCK) + "/decision", json=YES).status_code == 503
        kat.state = "COMPLETED"
        final = c.get(path).raise_for_status().json()
        assert final["finished"] and final["result"]["outcome"] == "ANSWERED"
        assert lines(postgres)[0][-1] and lines(postgres)[0][-2]
        assert c.post(path + "/end").json() == final
        assert len(kat.dials) == 1


@pytest.mark.parametrize("lost", [False, True])
def test_real_call_recovers_without_redial_and_needs_final_evidence(postgres, kat, lost):
    kat.timeout = lost
    with server(kat) as c:
        path = draft(c)
        view = c.post(path + "/decision", json=YES).raise_for_status().json()
        assert view["status"] == ("UNKNOWN" if lost else "ACCEPTED")
        assert not lines(postgres)[0][-1]
    with server(kat) as c:
        assert c.post(path + "/decision", json=YES).status_code == 409
        if lost:
            assert c.get(path).json()["status"] == "UNKNOWN"
            assert c.post(draft(c, MOCK) + "/decision", json=YES).status_code == 503
            assert not lines(postgres)[0][-1]
        else:
            assert c.post(path + "/end").json()["status"] == "CANCELED"
            assert lines(postgres)[0][-2]
            assert c.post(draft(c, MOCK) + "/decision", json=YES).status_code == 200
        assert len(kat.dials) == 1


def test_blocked_line_and_daily_limit_never_dispatch(postgres, kat):
    with server(kat) as c:
        c.app.state.phone.daily_total = 1
        mock = draft(c, MOCK)
        c.post(mock + "/decision", json=YES).raise_for_status()
        assert c.post(draft(c) + "/decision", json=YES).json()["error"]
        assert not kat.events and not lines(postgres)
        c.post(mock + "/end").raise_for_status()
        legacy = draft(c, "/phone-calls")
        kat.state = "BUSY"
        assert c.post(legacy + "/decision", json=YES).json()["status"] == "BUSY"
        view = c.post(draft(c) + "/decision", json=YES).json()
        assert "전체 발신 한도" in view["error"] and len(kat.dials) == 1
        ((_, _, entered, proof, closed),) = lines(postgres)
        assert not entered and proof and closed


def test_real_phone_is_web_only_and_keeps_original_login_and_shared_limit(
    postgres, kat, proxy, engine
):
    app = create_app()
    app.state.phone.client.transport = httpx.MockTransport(kat)
    app.state.phone.daily_per_user = 1
    origin = {"Origin": f"https://{HOST}"}
    with TestClient(app, base_url=f"https://{HOST}", headers=proxy) as c:
        first, second = issue(c), issue(c)
        auth = {"X-API-Key": first["api_key"]}
        assert "kat_phone" not in c.get("/api/config", headers=auth).json()
        assert c.post("/api" + PATH, json=SPEC, headers=auth).status_code in (404, 405)
        login(c, first)
        path = draft(c, headers=origin)
        login(c, second)
        assert c.get(path, headers=origin).status_code == 404
        assert c.post(path + "/decision", json=YES, headers=origin).status_code == 404
        assert c.post(path + "/end", headers=origin).status_code == 404
        assert not kat.events
        login(c, first)
        kat.state = "BUSY"
        assert c.post(path + "/decision", json=YES, headers=origin).json()["status"] == "BUSY"
        legacy = draft(c, "/api/phone-calls", headers=auth)
        assert "발신 한도" in c.post(legacy + "/decision", json=YES, headers=auth).json()["error"]
        assert len(kat.dials) == 1


@pytest.mark.parametrize("late", [False, True])
def test_real_agent_requires_original_approval_and_worker_after_restart(
    postgres, kat, gateway_api, monkeypatch, late
):
    if late:
        reserve = KatLines.reserve

        async def delayed(self, item):
            async with self.jobs._request() as cur:
                await cur.execute(
                    "UPDATE runtime.rt_task SET created_at=clock_timestamp()-interval '6 minutes' WHERE task_id=%s",
                    (active_turn.get().work.task_id,),
                )
            return await reserve(self, item)

        monkeypatch.setattr(KatLines, "reserve", delayed)
    sent, replies = gateway_api
    replies.extend([response(call("make_phone_call", **SPEC)), response(message("통화 중입니다."))])
    body = request("가상 매장에 문의", mode="openai", phone_route=ROUTE)
    with server(kat) as c:
        for unsupported in ({"mode": "mock"}, {"agent_loop": "7c"}, {"agent_loop": "7c-tools"}):
            assert c.post(QUEUE, json=body | unsupported).status_code == 422
        path = begin(c, body)
        approval = wait_for_run(c, path, "waiting_approval", timeout=10)["approval"]
        assert "요금" in approval["preview"]["notice"]
        assert "make_phone_call" in str(sent[0]["tools"]) and "simulate_phone_call" not in str(
            sent[0]["tools"]
        )
        assert begin(c, body) == path
        assert c.post(QUEUE, json=body | {"phone_route": "14-8-2"}).status_code == 409
        assert not kat.events and not lines(postgres)
    with server(kat) as c:
        restored = wait_for_run(c, path, "waiting_approval", timeout=10)
        assert restored["approval"] == approval and restored["phone_route"] == ROUTE
        kat.state = "BUSY"
        decision = YES | {"approval_id": approval["approval_id"]}
        c.post(path + "/decision", json=decision).raise_for_status()
        final = wait_for_run(c, path, "partial_failed", timeout=20, interval=0.1)
        assert final["phone_route"] == ROUTE
        call_id = approval["action"]["operation_id"]
        view = c.get(PATH + "/" + call_id).raise_for_status().json()
        if late:
            assert view["status"] == "SETUP_FAILED" and "7a 회선" in view["error"]
            assert not kat.events and not lines(postgres)
            return
        assert view["status"] == "BUSY" and len(kat.dials) == 1
        assert c.get("/phone-calls/" + call_id).status_code == 404
        assert c.post(PATH + "/" + call_id + "/decision", json=YES).status_code == 409
    assert_completed_turns(postgres, body, 2)
    ((claim, operation, entered, proof, closed),) = lines(postgres)
    assert claim and operation == UUID(call_id) and entered and proof and closed


def test_closed_page_does_not_keep_a_confirmed_ended_line(postgres, kat):
    with server(kat) as c:
        path = draft(c)
        c.post(path + "/decision", json=YES).raise_for_status()
        kat.state = "NO_ANSWER"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not lines(postgres)[0][-1]:
            time.sleep(0.05)
        assert lines(postgres)[0][-2] and len(kat.dials) == 1


@pytest.mark.parametrize("before_entry", [False, True])
def test_pre_dispatch_storage_failure_releases_without_call(
    postgres, kat, monkeypatch, before_entry
):
    async def unavailable(scope):
        raise OSError("일시적 저장 실패")

    with server(kat) as c:
        path = draft(c)
        if before_entry:

            async def invalid_agent(call):
                assert call.agent is not None
                raise ValueError("발신 진입 전 오류")

            monkeypatch.setattr(c.app.state.phone.lines, "enter", invalid_agent)
        else:
            monkeypatch.setattr(c.app.state.phone, "count_dial", unavailable)
        view = c.post(path + "/decision", json=YES).raise_for_status().json()
        assert view["finished"] and view["status"] == "SETUP_FAILED"
        assert not kat.dials
        if not before_entry:
            assert not kat.events
        ((_, _, entered, proof, closed),) = lines(postgres)
        assert not entered and proof and closed
        assert c.post(path + "/decision", json=YES).status_code == 409
        assert c.post(draft(c, MOCK) + "/decision", json=YES).status_code == 200


def test_receipt_write_retries_only_the_original_receipt(postgres, kat, monkeypatch):
    kat.state = "BUSY"
    monkeypatch.setattr(phone, "MAX_CALLS", 1)
    retrying, writable = Event(), Event()
    with server(kat) as c:
        path = draft(c)
        service = c.app.state.phone
        save = service.store.aput
        attempts = 0

        async def fail_receipt(ns, key, value, *args, **kwargs):
            nonlocal attempts
            if ns == phone.CALLS and value.get("receipt"):
                attempts += 1
                if not writable.is_set():
                    if attempts > 2:
                        retrying.set()
                    raise OSError("영수증 저장 실패")
            return await save(ns, key, value, *args, **kwargs)

        monkeypatch.setattr(service.store, "aput", fail_receipt)
        assert c.post(path + "/decision", json=YES).status_code == 503
        assert retrying.wait(5)
        assert c.post(PATH, json=SPEC).status_code == 429
        assert not lines(postgres)[0][-1]
        writable.set()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not lines(postgres)[0][-1]:
            time.sleep(0.05)
        assert lines(postgres)[0][-2] and attempts >= 4
        assert len(kat.dials) == 1
    with server(kat) as c:
        assert c.get(path).json()["status"] == "BUSY"
        deadline = time.monotonic() + 5
        while c.app.state.phone.lines.watching and time.monotonic() < deadline:
            time.sleep(0.05)
        assert draft(c) != path and len(kat.dials) == 1


def test_restart_with_prepared_agent_before_dispatch_has_no_live_call(postgres, kat, monkeypatch):
    with server(kat) as c:
        path = draft(c)
        service = c.app.state.phone
        original = service.store.aput

        async def crash(ns, key, value, *args, **kwargs):
            if ns == phone.CALLS and value.get("error"):
                raise OSError("중단")
            await original(ns, key, value, *args, **kwargs)
            if ns == phone.CALLS and value.get("agent"):
                raise OSError("발신 진입 전 저장 응답 유실")

        monkeypatch.setattr(service.store, "aput", crash)
        assert c.post(path + "/decision", json=YES).status_code == 503
        assert not kat.dials and not lines(postgres)[0][-1]
    with server(kat) as c:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not lines(postgres)[0][-1]:
            time.sleep(0.05)
        ((_, _, entered, proof, closed),) = lines(postgres)
        assert not entered and closed and proof and not kat.dials
        assert c.post(path + "/decision", json=YES).status_code == 409
        assert c.post(draft(c, MOCK) + "/decision", json=YES).status_code == 200


def test_missing_kat_never_falls_back_to_another_phone(postgres, monkeypatch):
    monkeypatch.delenv("KAT_API_KEY", raising=False)
    app = FastAPI()
    install_playground(app, shared=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 1234)) as c:
        config = c.get("/config").json()
        assert not config["kat_phone"] and config["mock_phone"]
        assert c.post(PATH, json=SPEC).status_code == 503
        body = request("가상 문의", mode="openai", phone_route=ROUTE)
        assert c.post(QUEUE, json=body).status_code == 503
        assert not c.app_state["runs"]


def test_account_cleanup_needs_confirmed_end(postgres, kat):
    with server(kat) as c:
        path = draft(c)
        c.post(path + "/decision", json=YES).raise_for_status()
        service = c.app.state.phone
        scope = service.calls[UUID(path.split("/")[-1])].approval.action.scope

        async def erase():
            async with service.lines.jobs.transaction() as cur:
                return await erase_turns(cur.connection, scope)

        assert not c.portal.call(erase) and not lines(postgres)[0][-1]
        assert c.post(path + "/end").json()["status"] == "CANCELED"
        assert c.portal.call(erase) and not lines(postgres)
        assert len(kat.dials) == 1
