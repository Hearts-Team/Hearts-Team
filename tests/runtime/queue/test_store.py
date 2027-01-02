"""두 API의 공통 PostgreSQL 접수, 대기 소비, 이벤트 재조회 경계."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from app.contracts import Scope
from app.runtime.queue.commands import Decision, Registry, Rejected, Request, Wait
from app.runtime.queue.store import Receipt, emit, one, proposal

from .helpers import database

pytestmark = pytest.mark.runtime_db


def actor():
    return Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4())


def request(*after, name="demo"):
    return Request(name=name, input_id=uuid4(), after=after)


def cancel():
    return Decision(command_id=uuid4(), action="cancel")


async def park(queue, run_id, reason="question", *, expired=False):
    """실행기 없이 대기 저장이 끝난 시점부터 검증한다."""
    wait_id, choice, checkpoint = uuid4(), uuid4(), uuid4()
    async with queue.transaction() as cur:
        operation, digest, targets = None, None, None
        if reason == "approval":
            row = await one(
                cur,
                """SELECT task_id,owner,handler FROM runtime.rt_run
                 JOIN runtime.rt_task USING(task_id) WHERE run_id=%s""",
                (run_id,),
            )
            operation = uuid4()
            digest, targets = proposal(
                queue.registry.lookup(row["handler"]),
                Scope.model_validate(row["owner"]),
                row["task_id"],
                choice,
                operation,
            )
        await cur.execute(
            """
            UPDATE runtime.rt_run SET state='waiting', job_id=NULL, kind=NULL, lane=NULL,
                ready_at=NULL, checkpoint_id=%s WHERE run_id=%s
            """,
            (checkpoint, run_id),
        )
        await cur.execute(
            """
            INSERT INTO runtime.rt_wait(wait_id,run_id,reason,choices,expires_at,
                                        operation_id,action_digest,approved_targets)
            VALUES (%s,%s,%s,%s,clock_timestamp()+%s,%s,%s,%s)
            """,
            (
                wait_id,
                run_id,
                reason,
                [choice],
                timedelta(minutes=-1 if expired else 5),
                operation,
                digest,
                targets,
            ),
        )
        await emit(cur, run_id, reason)
    return wait_id, choice, checkpoint


def interrupt_write(monkeypatch, queue, *, committed):
    transaction = queue.transaction

    @asynccontextmanager
    async def interrupted():
        async with transaction() as cur:
            yield cur
            if not committed:
                raise psycopg.OperationalError("before commit")
        raise psycopg.OperationalError("after commit")

    monkeypatch.setattr(queue, "transaction", interrupted)


def test_two_apis_share_receipts_and_only_the_exact_owner_can_replay(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, payload, key = actor(), request(), uuid4()
            first, replay = await asyncio.gather(
                a.direct(scope, payload, key), b.direct(scope, payload, key)
            )
            assert first == replay
            assert first.seq == 1
            assert await b.events(scope, first.run_id) == [{"seq": 1, "event": "accepted"}]
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await b.direct(scope, request(), key)
            for field in ("user_id", "assistant_id", "account_id"):
                other = scope.model_copy(update={field: uuid4()})
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await b.snapshot(other, first.run_id)
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await b.events(other, first.run_id)
                with pytest.raises(Rejected, match="NOT_FOUND"):
                    await b.decide(other, first.run_id, cancel())
                with pytest.raises(Rejected, match="INVALID_DEPENDENCY"):
                    await b.direct(other, request(first.task_id))
                assert (await b.direct(other, payload, key)).run_id != first.run_id
            old = a.registry.lookup("demo@1")
            b.registry = Registry(replace(old, version=2))
            assert await b.direct(scope, payload, key) == first
            assert (await b.direct(scope, payload)).handler == "demo@2"
            b.registry = Registry(replace(old, authorize=lambda *_: False))
            with pytest.raises(Rejected, match="FORBIDDEN"):
                await b.direct(scope, payload, key)

    asyncio.run(check())


def test_schedule_instant_and_dependency_set_are_canonical(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            x = await a.direct(scope, request())
            y = await b.direct(scope, request())
            key, due = uuid4(), datetime.now(UTC) + timedelta(days=1)
            payload = request(x.task_id, y.task_id, x.task_id)
            first = await a.scheduled(scope, payload, key, due)
            reordered = payload.model_copy(update={"after": (y.task_id, x.task_id)})
            local = due.astimezone(timezone(timedelta(hours=9)))
            assert await b.scheduled(scope, reordered, key, local) == first
            assert await b.scheduled(scope, payload, key, due + timedelta(days=1)) != first
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await b.scheduled(scope, payload.model_copy(update={"after": ()}), key, due)
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    """
                    SELECT ready_at,lane,kind,array_agg(parent) AS parents FROM runtime.rt_run
                    JOIN runtime.rt_dependency USING(task_id)
                    WHERE run_id=%s GROUP BY run_id
                    """,
                    (first.run_id,),
                )
                assert (row["ready_at"], row["lane"], row["kind"]) == (due, "background", "think")
                assert set(row["parents"]) == {x.task_id, y.task_id}

    asyncio.run(check())


@pytest.mark.parametrize("committed", [False, True], ids=["rollback", "lost-response"])
def test_submit_and_cancel_recover_at_the_commit_boundary(reopen, monkeypatch, committed):
    async def check():
        async with database(reopen) as (a, b):
            scope, payload, key = actor(), request(), uuid4()
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=committed)
                with pytest.raises(Rejected, match="SUBMIT_UNCONFIRMED") as error:
                    await a.direct(scope, payload, key)
                assert error.value.status == 503
                async with b.transaction() as cur:
                    counts = await one(
                        cur,
                        """
                        SELECT (SELECT count(*) FROM runtime.rt_task) AS tasks,
                               (SELECT count(*) FROM runtime.rt_run) AS runs,
                               (SELECT count(*) FROM runtime.rt_event) AS events
                        """,
                    )
                    assert counts == dict.fromkeys(("tasks", "runs", "events"), int(committed))
                receipt = await b.direct(scope, payload, key)
                command = cancel()
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await a.decide(scope, receipt.run_id, command)
                state = await b.snapshot(scope, receipt.run_id)
                assert state.state == ("ended" if committed else "ready")
                assert state.revision == (2 if committed else 1)
                closed = await b.decide(scope, receipt.run_id, command)
                assert closed.seq == 2
                assert await b.direct(scope, payload, key) == receipt
                assert await b.events(scope, receipt.run_id) == [
                    {"seq": 1, "event": "accepted"},
                    {"seq": 2, "event": "cancelled"},
                ]
                assert await b.events(scope, receipt.run_id, after=closed.seq) == []

    asyncio.run(check())


@pytest.mark.parametrize(
    "before,personal,background,waiting,code",
    [
        (127, False, False, True, "QUEUE_FULL"),
        (31, False, False, False, "QUEUE_FULL"),
        (63, False, True, True, "BACKGROUND_FULL"),
        (15, False, True, False, "BACKGROUND_FULL"),
        (11, True, False, True, "USER_LIMIT"),
        (7, True, False, False, "USER_LIMIT"),
        (3, True, True, False, "USER_LIMIT"),
    ],
)
def test_two_apis_compete_for_the_last_shared_slot(
    reopen, before, personal, background, waiting, code
):
    async def check():
        async with database(reopen) as (a, b):
            scope, due = actor(), datetime.now(UTC)

            def owner():
                return scope.model_copy(update={"account_id": uuid4()}) if personal else actor()

            async def submit(queue, scope, key, read=False):
                if read:
                    return await queue.read(scope, collection, key)
                if background:
                    return await queue.scheduled(scope, payload, key, due)
                return await queue.direct(scope, payload, key)

            payload, collection = request(), request(name="collect")
            for _ in range(before):
                accepted = await submit(a, owner(), uuid4())
                if waiting:
                    await park(a, accepted.run_id)
            # 예약 작업과 독립 조회도 같은 백그라운드 한도에서 경합한다.
            attempts = [(a, owner(), uuid4(), False), (b, owner(), uuid4(), background)]
            results = await asyncio.gather(
                *(submit(*args) for args in attempts), return_exceptions=True
            )
            assert sum(isinstance(result, Receipt) for result in results) == 1
            winner = 0 if isinstance(results[0], Receipt) else 1
            loser = results[1 - winner]
            assert isinstance(loser, Rejected)
            assert (loser.status, loser.code) == (429 if personal else 503, code)
            _, who, key, read = attempts[winner]
            assert await submit(b, who, key, read) == results[winner]
            await b.decide(who, results[winner].run_id, cancel())
            assert (await submit(*attempts[1 - winner])).seq == 1

    asyncio.run(check())


@pytest.mark.parametrize(
    "reason,action,kind", [("question", "answer", "think"), ("approval", "approve", "change")]
)
def test_decision_replays_one_successor_and_ordered_events(reopen, reason, action, kind):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            wait_id, choice, checkpoint = await park(a, run.run_id, reason)
            before = await b.snapshot(scope, run.run_id)
            assert (before.wait_id, before.reason, before.choices) == (wait_id, reason, (choice,))
            command = Decision(command_id=uuid4(), action=action, wait_id=wait_id, value_id=choice)
            wrong = "answer" if action == "approve" else "approve"
            for change, code in [
                ({"wait_id": uuid4()}, "STALE_WAIT"),
                ({"action": wrong}, "STALE_WAIT"),
                ({"value_id": uuid4()}, "INVALID_CHOICE"),
            ]:
                with pytest.raises(Rejected, match=code):
                    await b.decide(scope, run.run_id, command.model_copy(update=change))
            assert await a.snapshot(scope, run.run_id) == before
            first, second = await asyncio.gather(
                a.decide(scope, run.run_id, command), b.decide(scope, run.run_id, command)
            )
            assert first == second
            assert first.seq == 3
            after = await a.snapshot(scope, run.run_id)
            assert (after.state, after.revision, after.wait_id, after.choices) == (
                "ready",
                3,
                None,
                (),
            )
            assert await b.events(scope, run.run_id, after=run.seq) == [
                {"seq": 2, "event": reason},
                {"seq": 3, "event": action},
            ]
            async with b.transaction() as cur:
                row = await one(
                    cur,
                    """
                    SELECT consumed,next_job,job_id,kind,lane,checkpoint_id,value_id,r.operation_id,
                           w.operation_id AS decision_operation,expires_at,start_before
                    FROM runtime.rt_run r JOIN runtime.rt_wait w USING(run_id)
                    WHERE wait_id=%s
                    """,
                    (wait_id,),
                )
                assert row["consumed"] == action
                assert row["next_job"] == row["job_id"]
                assert (row["kind"], row["lane"]) == (kind, "user")
                assert (row["checkpoint_id"], row["value_id"]) == (checkpoint, choice)
                assert (row["operation_id"] is not None) == (action == "approve")
                assert row["operation_id"] == row["decision_operation"]
                assert row["start_before"] == (row["expires_at"] if action == "approve" else None)
            with pytest.raises(Rejected, match="KEY_CONFLICT"):
                await b.decide(scope, run.run_id, command.model_copy(update={"value_id": uuid4()}))
            with pytest.raises(Rejected, match="STALE_WAIT"):
                await b.decide(
                    scope, run.run_id, command.model_copy(update={"command_id": uuid4()})
                )

    asyncio.run(check())


def test_expired_wait_cannot_resume_and_one_command_cannot_stop_two_runs(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            first = await a.direct(scope, request())
            second = await b.direct(scope, request())
            wait, value, _ = await park(a, first.run_id, "approval", expired=True)
            with pytest.raises(Rejected, match="STALE_WAIT"):
                await b.decide(
                    scope,
                    first.run_id,
                    Decision(command_id=uuid4(), action="approve", wait_id=wait, value_id=value),
                )
            assert await a.events(scope, first.run_id, after=2) == []
            command = cancel()
            results = await asyncio.gather(
                a.decide(scope, first.run_id, command),
                b.decide(scope, second.run_id, command),
                return_exceptions=True,
            )
            assert sum(isinstance(result, Receipt) for result in results) == 1
            for run, result in zip((first, second), results, strict=True):
                snapshot = await b.snapshot(scope, run.run_id)
                if isinstance(result, Receipt):
                    assert snapshot.outcome == "cancelled"
                    assert snapshot.wait_id is None
                    assert await a.decide(scope, run.run_id, command) == result
                    with pytest.raises(Rejected, match="ENDED"):
                        await b.decide(scope, run.run_id, cancel())
                else:
                    assert isinstance(result, Rejected) and result.code == "KEY_CONFLICT"
                    assert snapshot.outcome is None

    asyncio.run(check())


def test_reject_consumes_approval_and_cancel_cannot_overwrite_it(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            run = await a.direct(scope, request())
            wait, _, _ = await park(a, run.run_id, "approval")
            reject = Decision(command_id=uuid4(), action="reject", wait_id=wait)
            result = await a.decide(scope, run.run_id, reject)
            assert await b.decide(scope, run.run_id, reject) == result
            with pytest.raises(Rejected, match="ENDED"):
                await b.decide(scope, run.run_id, cancel())
            snapshot = await a.snapshot(scope, run.run_id)
            assert (snapshot.state, snapshot.outcome, snapshot.wait_id) == (
                "ended",
                "rejected",
                None,
            )
            assert await b.events(scope, run.run_id, after=2) == [{"seq": 3, "event": "rejected"}]

    asyncio.run(check())


def test_lookup_is_read_only_and_original_event_has_a_distinct_key(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope, key = actor(), uuid4()
            assert await a.request_status(scope, key) is None
            run = await b.direct(scope, request(), key)
            assert await a.request_status(scope, key) == run
            assert await a.request_status(actor(), key) is None
            with pytest.raises(Rejected, match="INVALID_CURSOR"):
                await b.events(scope, run.run_id, after=2)
            with pytest.raises(psycopg.errors.UniqueViolation):
                async with b.transaction() as cur:
                    await emit(cur, run.run_id, "accepted")
            assert (await b.snapshot(scope, run.run_id)).revision == 1
            assert (await a.decide(scope, run.run_id, cancel())).seq == 2
            async with a.transaction() as cur:
                await cur.execute("SELECT event_key FROM runtime.rt_event ORDER BY seq")
                assert [e["event_key"] for e in await cur.fetchall()] == [
                    "queue:accepted:0",
                    "queue:cancelled:0",
                ]

    asyncio.run(check())


def test_prune_protects_an_occupied_ticket_and_dependent_task(reopen):
    async def check():
        async with database(reopen) as (a, b):
            scope = actor()
            key = uuid4()
            first = await a.direct(scope, request(), key)
            child = await b.direct(scope, request(first.task_id))
            instance = await a.register()
            await a.transition(instance, "active")
            t = await a.claim(instance, 0, uuid4())
            await b.decide(scope, first.run_id, cancel())
            cutoff = datetime.now(UTC) + timedelta(seconds=1)
            assert await b.prune(cutoff) == 0
            assert await b.sweep() == 1
            assert await b.prune(cutoff) == 1
            assert await a.request_status(scope, key) == first
            with pytest.raises(Rejected, match="NOT_FOUND"):
                await b.snapshot(scope, child.run_id)
            assert await a.release(t)
            assert await b.prune(cutoff) == 1
            assert await a.request_status(scope, key) is None

    asyncio.run(check())


def test_text_answer_belongs_to_this_scope_wait_and_checkpoint(reopen, monkeypatch):
    async def check():
        async with database(reopen) as (a, b):
            scope, checkpoint = actor(), uuid4()
            allowed = set()
            spec = replace(
                a.registry.lookup("demo@1"), authorize_answer=lambda *args: args in allowed
            )
            a.registry = b.registry = Registry(spec)
            run = await a.direct(scope, request())
            node = await a.register()
            await a.transition(node, "active")
            t = await a.claim(node, 0, uuid4())
            assert await a.enter(t, uuid4())
            assert await a.settle(
                t,
                Wait(
                    reason="question",
                    choices=(),
                    checkpoint_id=checkpoint,
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                ),
            )
            assert await a.release(t)
            view = await b.snapshot(scope, run.run_id)
            assert view.reason == "question" and view.choices == ()
            response = uuid4()
            answer = Decision(
                command_id=uuid4(), action="answer", wait_id=view.wait_id, value_id=response
            )
            allowed.update(
                {
                    (scope, uuid4(), checkpoint, response),
                    (actor(), view.wait_id, checkpoint, response),
                }
            )
            with pytest.raises(Rejected, match="INVALID_ANSWER"):
                await b.decide(scope, run.run_id, answer)
            allowed.add((scope, view.wait_id, checkpoint, response))
            with monkeypatch.context() as patch:
                interrupt_write(patch, a, committed=False)
                with pytest.raises(Rejected, match="DECISION_UNCONFIRMED"):
                    await a.decide(scope, run.run_id, answer)
            assert await b.snapshot(scope, run.run_id) == view
            assert (await b.decide(scope, run.run_id, answer)).seq == view.revision + 1
            resumed = await a.claim(node, 0, uuid4())
            _, work = await a.enter(resumed, uuid4())
            assert work.value_id == response and work.checkpoint_id == checkpoint
            allowed.clear()
            with pytest.raises(Rejected, match="INVALID_ANSWER"):
                await a.check(resumed)

    asyncio.run(check())
