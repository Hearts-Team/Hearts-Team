"""14-8-3 · 같은 7a 큐에서 장애가 풀리기 전에 다른 기능이 끝나는지 확인한다."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from threading import Event
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from app.core.worker import active_turn
from app.interaction import phone
from app.runtime import graph, runs
from app.runtime.kat_phone import KatLines
from app.runtime.queue.commands import Decision
from tests.interaction.test_phone import sample_report, wait_for_report

from ..api_helpers import wait_for_run
from ..openai_helpers import call, message, response
from ..run_helpers import DATABASE, until
from ..test_playground_queue import begin, request, turns
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from .test_browser_session import Engine, browser, evidence, submitted
from .test_kat_phone import PATH, ROUTE, SPEC, YES, server
from .test_kat_phone import draft as kat_draft
from .test_kat_phone import kat as kat
from .test_kat_phone import lines as kat_lines
from .test_mock_phone import ACCEPT, advance, draft, lines

pytestmark = pytest.mark.runtime_db


def check_chat(client):
    body = request()
    path = begin(client, body)
    view = wait_for_run(client, path, "completed", timeout=10)
    # 완료 화면은 티켓 정산과 공통 실행 자리 반납보다 먼저 보일 수 있다.
    client.portal.call(until, lambda: not client.app_state["runs"][UUID(view["run_id"])].active)
    assert view["message"] and begin(client, body) == path


def check_browser(client, postgres, replies, engine):
    path = begin(client, submitted(replies, tools=True))
    view = wait_for_run(client, path, "completed", timeout=10)
    assert "Installation" in view["message"]
    [(_, receipt, result, consumed, cancelled, _, event)] = evidence(postgres)
    assert consumed and event and not cancelled and result["cleaned"]
    assert len(engine.actions) == 1 and engine.closed == [str(receipt)]
    return UUID(view["run_id"])


def approve_call(client, replies, *, answer=None):
    replies.append(response(call("make_phone_call", **SPEC)))
    body = request("가상 매장에 문의", mode="openai", phone_route=ROUTE)
    path = begin(client, body)
    view = wait_for_run(client, path, "waiting_approval", timeout=10)
    client.portal.call(until, lambda: not client.app_state["runs"][UUID(view["run_id"])].active)
    approval = view["approval"]
    decision = YES | {"approval_id": approval["approval_id"]}
    if answer:
        replies.append(response(message(answer)))
    client.post(path + "/decision", json=decision).raise_for_status()
    return path, PATH + "/" + approval["action"]["operation_id"]


def check_result(client, path, outcome):
    status = "completed" if outcome == "succeeded" else "partial_failed"
    final = wait_for_run(client, path, status, timeout=10)
    assert [row["outcome"] for row in final["result_preview"]["fields"]] == [outcome]


@contextmanager
def hold_line(key, *, receipt=False):
    # postgres 픽스처가 검사한 일회용 DB에서 서버와 다른 거래로 원 회선만 잠근다.
    table = "rt_kat_line" if receipt else "rt_resource"
    with psycopg.connect(DATABASE) as lock:
        assert lock.execute(
            f"SELECT call_id FROM runtime.{table} WHERE call_id=%s FOR UPDATE", (key,)
        ).fetchone()
        yield lock


@pytest.mark.parametrize(
    ("phase", "expire"), [("enter", False), ("enter", True), ("release", False)]
)
def test_busy_kat_row_does_not_take_dispatch_lock(postgres, kat, monkeypatch, phase, expire):
    kat.state = "BUSY"
    ready, resume = Event(), asyncio.Event()
    original = getattr(KatLines, phase)

    async def pause(self, item):
        ready.set()
        await resume.wait()
        return await original(self, item)

    monkeypatch.setattr(KatLines, phase, pause)
    with server(kat) as client, ThreadPoolExecutor(1) as pool:
        path = kat_draft(client)
        decision = pool.submit(client.post, path + "/decision", json=YES)
        try:
            assert ready.wait(10)
            with hold_line(path.split("/")[-1], receipt=phase == "enter") as lock:
                client.portal.call(resume.set)

                # 실제로 전화 처리가 이 거래를 기다리고 있을 때만 독립 요청을 확인한다.
                def blocked():
                    return lock.execute(
                        """SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database()
                               AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))"""
                    ).fetchone()[0]

                asyncio.run(until(blocked))
                with psycopg.connect(DATABASE) as probe:
                    # 배정기가 잠깐 잡는 정상 경합은 허용한다.
                    probe.execute("SET LOCAL lock_timeout = '1s'")
                    assert probe.execute(
                        "SELECT 1 FROM runtime.rt_policy WHERE name='claim' FOR UPDATE"
                    ).fetchone()
                check_chat(client)
                assert not decision.done()
                if expire:
                    lock.execute(
                        "UPDATE runtime.rt_kat_line SET allowed_until=clock_timestamp() WHERE call_id=%s",
                        (path.split("/")[-1],),
                    )
        finally:
            client.portal.call(resume.set)
        status = decision.result().raise_for_status().json()["status"]
        [(_, _, entered, proof, closed)] = kat_lines(postgres)
        assert proof and closed
        if expire:
            assert status == "SETUP_FAILED" and not entered and not kat.dials
        else:
            assert status == "BUSY" and entered and len(kat.dials) == 1


def test_locked_mock_line_does_not_stop_dispatch(postgres, gateway_api, monkeypatch):
    engine = Engine()
    with browser(monkeypatch, engine) as client:
        path = draft(client)
        client.post(path + "/decision", json=ACCEPT).raise_for_status()
        jobs = client.app_state["storage"].turns._jobs
        # 별도 거래가 원 회선을 점유한 채 모의 종료 시각이 지났다.
        key = path.split("/")[-1]
        with hold_line(key):
            advance(
                client,
                "UPDATE runtime.rt_mock_line SET end_at=clock_timestamp() WHERE call_id=%s",
                (key,),
            )
            client.portal.call(jobs.sweep)
            assert client.post(draft(client) + "/decision", json=ACCEPT).status_code == 503
            assert not lines(postgres)[0][2]
            check_chat(client)
            check_browser(client, postgres, gateway_api[1], engine)
        client.portal.call(jobs.sweep)
        assert lines(postgres)[0][3]
        assert client.get(path).raise_for_status().json()["finished"]


@pytest.mark.parametrize("receipt", [False, True])
def test_locked_expired_phone_does_not_stop_periodic_cleanup(postgres, kat, receipt):
    kat.state = "BUSY"
    with server(kat) as client:
        original = kat_draft(client)
        client.post(original + "/decision", json=YES).raise_for_status()
        [(_, key, _, proof, closed)] = kat_lines(postgres)
        assert proof and closed
        jobs = client.app_state["storage"].turns._jobs
        advance(
            client,
            "UPDATE runtime.rt_resource SET closed_at=clock_timestamp()-interval '1 day' WHERE call_id=%s",
            (key,),
        )
        with hold_line(key, receipt=receipt):
            client.portal.call(jobs.prune_turns)
            assert kat_lines(postgres)[0][3] == proof
            check_chat(client)
        client.portal.call(jobs.prune_turns)
        assert not kat_lines(postgres) and len(kat.dials) == 1


def test_locked_browser_reply_does_not_stop_periodic_cleanup(
    postgres, gateway_api, monkeypatch, caplog
):
    engine = Engine()
    with browser(monkeypatch, engine) as client:
        run_id = check_browser(client, postgres, gateway_api[1], engine)
        jobs = client.app_state["storage"].turns._jobs
        # 완료 화면 뒤에 티켓 반납이 끝나야 이 턴이 실제 삭제 대상이 된다.
        client.portal.call(until, lambda: turns(postgres)[0]["released"])
        assert turns(postgres)[0]["result_id"] == run_id
        advance(
            client,
            "UPDATE runtime.rt_run SET ended_at=clock_timestamp()-interval '1 day' WHERE result_id=%s",
            (run_id,),
        )

        async def sweep():
            jobs._next_prune = 0
            await jobs.sweep()

        # 상위 행의 SKIP LOCKED만으로는 함께 지울 하위 응답의 잠금을 건너뛸 수 없다.
        with psycopg.connect(DATABASE) as lock:
            assert lock.execute(
                "SELECT command_id FROM runtime.rt_feature_reply FOR UPDATE"
            ).fetchone()
            client.portal.call(sweep)
            assert "7a 만료 기록 잠금으로 정리 보류" in caplog.messages
            assert evidence(postgres)
            check_chat(client)
        client.portal.call(sweep)
        assert not evidence(postgres)


def test_phone_status_timeout_and_full_line_leave_chat_and_browser_running(
    postgres, kat, gateway_api, monkeypatch
):
    engine = Engine()
    checking = Event()
    monkeypatch.setattr(phone, "POLL_SECONDS", 0.1)

    def transport(req):
        if req.url.path.endswith(kat.request_id) and kat.state == "ACCEPTED":
            checking.set()
            raise httpx.ReadTimeout("통화 상태 응답 없음")
        return kat(req)

    _, replies = gateway_api
    with browser(monkeypatch, engine, client_factory=partial(server, transport)) as client:
        path, original = approve_call(client, replies)
        assert checking.wait(10)
        second = draft(client)
        assert client.post(second + "/decision", json=ACCEPT).status_code == 503
        check_chat(client)
        check_browser(client, postgres, replies, engine)
        assert client.get(path).json()["status"] == "running"
        [(claim, operation, entered, proof, closed)] = kat_lines(postgres)
        assert claim and str(operation) == original.split("/")[-1] and entered
        assert not proof and not closed and len(kat.dials) == 1
        replies.append(response(message("응답 없음")))
        kat.state = "NO_ANSWER"
        check_result(client, path, "failed")
        assert client.get(original).json()["status"] == "NO_ANSWER"
        assert kat_lines(postgres)[0][3]
        client.post(second + "/decision", json=ACCEPT).raise_for_status()
        client.post(second + "/end").raise_for_status()
        assert len(kat.dials) == 1


def test_missing_report_releases_line_and_late_report_only_resumes_original(
    postgres, kat, gateway_api, monkeypatch
):
    kat.state = "COMPLETED"
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    # 대기 중 공통 실행 자리까지 붙들면 독립 요청을 받을 수 없다.
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)
    engine = Engine()
    sent, replies = gateway_api
    with browser(monkeypatch, engine, client_factory=partial(server, kat)) as client:
        path, original = approve_call(client, replies)
        assert wait_for_report(client, path)["status"] == "running"
        [(claim, _, entered, proof, closed)] = kat_lines(postgres)
        assert claim and entered and proof and closed
        assert client.get(original).json()["result"] is None
        check_chat(client)
        check_browser(client, postgres, replies, engine)
        assert client.get(path).json()["status"] == "running"
        headers, body = sample_report(original)
        replies.append(response(message("문의 완료")))
        for _ in range(2):
            client.post("/kat/result", headers=headers, json=body).raise_for_status()
        check_result(client, path, "succeeded")
        assert len(kat.dials) == 1 and len(sent) == 3
        assert kat_lines(postgres)[0][3] == proof


def test_no_report_by_deadline_is_unknown_even_if_a_report_arrives_later(
    postgres, kat, gateway_api, monkeypatch
):
    kat.state = "COMPLETED"
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    monkeypatch.setattr(graph, "RESULT_WAIT_SECONDS", 0.1)
    sent, replies = gateway_api
    with server(kat) as client:
        path, original = approve_call(client, replies, answer="처리 결과 미확인")
        check_result(client, path, "unknown")
        assert client.get(original).json()["result"] is None
        headers, body = sample_report(original)
        client.post("/kat/result", headers=headers, json=body).raise_for_status()
        assert client.get(original).json()["result"] == body
        check_result(client, path, "unknown")
        assert len(sent) == 2 and len(kat.dials) == 1 and kat_lines(postgres)[0][3]


def test_lost_dial_reply_keeps_only_the_phone_blocked(postgres, kat, gateway_api, monkeypatch):
    kat.timeout = True
    engine = Engine()
    with browser(monkeypatch, engine, client_factory=partial(server, kat)) as client:
        path = kat_draft(client)
        assert client.post(path + "/decision", json=YES).json()["status"] == "UNKNOWN"
        assert client.post(path + "/decision", json=YES).status_code == 409
        assert client.post(draft(client) + "/decision", json=ACCEPT).status_code == 503
        check_chat(client)
        check_browser(client, postgres, gateway_api[1], engine)
        assert client.get(path).json()["status"] == "UNKNOWN"
        [(_, _, entered, proof, closed)] = kat_lines(postgres)
        assert entered and not (proof or closed) and len(kat.dials) == 1


def test_dropped_browser_does_not_block_phone_or_chat(postgres, kat, gateway_api, monkeypatch):
    engine = Engine("crash")
    kat.state = "COMPLETED"
    monkeypatch.setattr(phone, "RESULT_GRACE_SECONDS", 0)
    sent, replies = gateway_api
    with browser(monkeypatch, engine, client_factory=partial(server, kat)) as client:
        browser_replies = []
        body = submitted(browser_replies)
        opening, after_browser = browser_replies
        replies.append(opening)
        path = begin(client, body)
        try:
            assert engine.started.wait(10)
            check_chat(client)
            phone_path, original = approve_call(client, replies, answer="문의 완료")
            wait_for_report(client, phone_path)
            headers, report = sample_report(original)
            client.post("/kat/result", headers=headers, json=report).raise_for_status()
            check_result(client, phone_path, "succeeded")
            assert kat_lines(postgres)[0][3] and len(kat.dials) == 1
            assert client.get(path).json()["status"] == "running"
        finally:
            replies.append(after_browser)
            client.portal.call(engine.drop.set)
        wait_for_run(client, path, "partial_failed", timeout=10)
        assert begin(client, body) == path
        [(_, _, result, consumed, cancelled, proof, event)] = evidence(postgres)
        assert cancelled and not (result or consumed or proof or event)
        assert len(engine.actions) == 1 and not engine.closed
        assert len(sent) == 4 and len(kat.dials) == 1
        check_chat(client)


def test_lost_worker_during_setup_releases_line_without_dial(
    postgres, kat, gateway_api, monkeypatch
):
    preparing, resume = Event(), asyncio.Event()
    assigned = []
    with server(kat) as client:
        service = client.app.state.phone
        setup = service.client.setup

        async def paused_setup():
            assigned.append(active_turn.get().work)
            preparing.set()
            await resume.wait()
            return await setup()

        monkeypatch.setattr(service.client, "setup", paused_setup)
        try:
            _, original = approve_call(client, gateway_api[1])
            assert preparing.wait(10)
            (work,) = assigned
            client.portal.call(
                service.lines.jobs.decide,
                work.scope,
                work.ticket.run_id,
                Decision(command_id=uuid4(), action="cancel"),
            )
            check_chat(client)
        finally:
            client.portal.call(resume.set)
        client.portal.call(service.drain)
        assert client.get(original).json()["status"] == "SETUP_FAILED"
        [(claim, _, _, proof, closed)] = kat_lines(postgres)
        assert claim == work.ticket.claim_id and proof and closed and not kat.dials


def test_restart_after_worker_stops_during_call_does_not_redial(postgres, kat, gateway_api):
    sent, replies = gateway_api
    with server(kat) as client:
        path, original = approve_call(client, replies)
        key = UUID(original.split("/")[-1])
        calls = client.app.state.phone.calls
        client.portal.call(until, lambda: key in calls and calls[key]._waiting)
        [(claim, operation, entered, proof, closed)] = kat_lines(postgres)
        assert claim and operation == key and entered and not (proof or closed)
    with server(kat) as client:
        check_chat(client)
        assert not kat_lines(postgres)[0][-1]
        assert client.post(original + "/decision", json=YES).status_code == 409
        kat.state = "NO_ANSWER"
        final = wait_for_run(client, path, "failed", timeout=15, interval=0.1)
        assert "다시 실행하지 않았습니다" in final["message"]
        [(same, operation, _, proof, closed)] = kat_lines(postgres)
        assert same == claim and operation == key and proof and closed
        assert len(kat.dials) == len(sent) == 1
        assert postgres.execute(
            "SELECT released FROM runtime.rt_ticket WHERE claim_id=%s", (claim,)
        ).fetchone() == (True,)
