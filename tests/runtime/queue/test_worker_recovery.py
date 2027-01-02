"""7a 워커 중단·복구·롤백·확인 게이트와 영수증 멱등성 시험."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from langgraph.store.memory import InMemoryStore

from app.contracts import ToolResult
from app.core.send_guard import check_input
from app.core.worker import active_turn
from app.integration.venues import Book, FixtureRequest
from app.interaction.phone import PhoneService, phone_tool
from app.playground import scope_for
from app.runtime import clarification, queued_turn, runs
from app.runtime.checkpoint import RUNS
from app.runtime.demo import DemoModel
from app.runtime.queue.commands import Decision, Handler, Producer, Registry, Rejected, Request
from app.runtime.queue.jobs import JobQueue
from app.runtime.queue.pool import WorkerPool
from app.runtime.queued_turn import _Jobs, erase_turns
from app.runtime.resume_turn import ResumeWrite, WaitConflict
from app.runtime.worker_turn import TurnLease

from ..api_helpers import (
    local_client,
    shared_client,
    wait_for_run,
    web,
)
from ..run_helpers import Bank, call, question, script, until, use
from ..test_playground_queue import (
    QUEUE,
    RESUME_SNAPSHOT,
    assert_completed_turns,
    assert_resumed_once,
    begin,
    confirmation_gate,
    direct,
    has_queue,
    pending_input,
    request,
    resume_snapshot,
    turns,
)
from ..test_playground_queue import gateway_api as gateway_api
from ..test_playground_queue import postgres as postgres
from .helpers import complete, database
from .test_recovery import expire
from .test_resources import activate, actor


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
