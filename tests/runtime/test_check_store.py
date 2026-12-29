"""제안 확인 접수와 실행 본문의 동시 변경·보관 경계."""

import asyncio
from contextlib import AsyncExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.contracts import Scope
from app.runtime import check_store, router
from app.runtime.check_state import identify_target
from app.runtime.check_store import CheckConflict, CheckCorrupt, CheckStore, TargetChange
from app.runtime.checkpoint import RUNS, RuntimeStore

from .check_fakes import CheckExample
from .run_helpers import DATABASE
from .test_check_acceptance import body, path, serve
from .test_check_execution import approve, enable_execution, prepare

# 메모리 잠금과 PostgreSQL 행 잠금은 서로 다른 경로를 사용한다.
pytestmark = [
    pytest.mark.usefixtures("check_records"),
    pytest.mark.parametrize(
        "reopen",
        [
            "memory",
            pytest.param(
                "postgres",
                marks=[
                    pytest.mark.runtime_db,
                    pytest.mark.skipif(not DATABASE, reason="DB 주소 없음"),
                ],
            ),
        ],
        indirect=True,
    ),
]


def test_single_check_per_proposal_across_stores(reopen, monkeypatch):
    async def scenario():
        now = datetime.now(UTC)
        until = now + timedelta(days=1)
        scope = Scope(user_id=uuid4(), assistant_id=uuid4())
        proposals = [uuid4(), uuid4()]
        key, problem = uuid4().hex, uuid4().hex + uuid4().hex
        requests = [uuid4(), uuid4()]

        async def submit(store, proposal, request):
            run_id = uuid4()
            initial = {
                "scope": scope.model_dump(mode="json"),
                "run_id": str(run_id),
                "task_id": str(uuid4()),
                "request_id": str(request),
                "proposal_id": str(proposal),
                "problem_key": problem,
                "version": 1,
                "transition_id": str(uuid4()),
            }
            return await store.reserve(scope, proposal, request, run_id, {"check": initial}, until)

        # 메모리는 한 저장소의 두 인스턴스, PostgreSQL은 독립된 두 연결 풀에서 경쟁한다.
        async with reopen() as left, reopen() as right:
            a, b = CheckStore(left, lambda: now), CheckStore(right, lambda: now)
            # 마지막 행을 쓴 직후에 실패해도 요청·제안·문제 키만 남아서는 안 된다.
            put = check_store._Rows.put

            async def interrupt(rows, namespace, *args, **kwargs):
                await put(rows, namespace, *args, **kwargs)
                if namespace == RUNS:
                    raise OSError

            with monkeypatch.context() as patch:
                patch.setattr(check_store._Rows, "put", interrupt)
                with pytest.raises(OSError):
                    await submit(a, proposals[0], requests[0])
            assert await b.confirm(scope, proposals[0], requests[0]) is None

            race = await asyncio.gather(
                submit(a, proposals[0], requests[0]),
                submit(b, proposals[1], requests[1]),
                return_exceptions=True,
            )
            accepted = next(index for index, item in enumerate(race) if isinstance(item, UUID))
            proposal, run = proposals[accepted], race[accepted]
            assert isinstance(race[1 - accepted], CheckConflict)
            assert await b.confirm(scope, proposals[1 - accepted], requests[1 - accepted]) is None
            # 경합에서 탈락한 요청 ID도 승자 제안의 별칭으로 연결할 수 있다.
            assert await asyncio.gather(
                submit(a, proposal, requests[0]), submit(b, proposal, requests[1])
            ) == [run, run]
            assert await a.confirm(scope, proposal, uuid4()) is None
            with pytest.raises(CheckConflict):
                await a.lookup(scope, uuid4(), requests[0])
            assert (
                await b.lookup(
                    scope.model_copy(update={"account_id": uuid4()}), proposal, requests[0]
                )
                is None
            )
            first, second = await asyncio.gather(
                a.ensure_target(key, until), b.ensure_target(key, until + timedelta(hours=1))
            )
            assert first == second and first["status"] == "unknown"

            initial = (await a.body(run))["check"]
            assert await b.verify_history(run, {"check": initial})
            closed = {"closed_check": dict(initial, version=2, transition_id=str(uuid4()))}
            competing = {"check": dict(initial, version=2, transition_id=str(uuid4()))}
            results = await asyncio.gather(
                a.save(run, closed, 1), b.save(run, competing, 1), return_exceptions=True
            )
            assert results.count(None) == 1
            assert isinstance(results[1 - results.index(None)], CheckConflict)
            winner = (closed, competing)[results.index(None)]

        async with reopen() as fresh:
            store = CheckStore(fresh, lambda: now)
            assert await store.body(run) == winner
            assert (await fresh.store.aget(RUNS, str(run))).value == winner
            if isinstance(fresh.store, RuntimeStore):
                async with fresh.store.conn.connection() as conn:
                    await conn.execute(
                        "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                        (RUNS[0], str(run)),
                    )
                await fresh.store.sweep_ttl()
            now += timedelta(hours=2)
            assert await store.body(run) is None
            assert not await store.verify_history(run, winner)
            assert await fresh.store.aget(RUNS, str(run)) is None
            for request in requests:
                assert await store.lookup(scope, proposal, request) == run
            with pytest.raises(CheckConflict):
                await store.lookup(scope, proposal, uuid4())
            with pytest.raises(CheckConflict):
                await submit(store, uuid4(), uuid4())
            assert await store.ensure_target(key, until + timedelta(days=1)) == first

            if not isinstance(fresh.store, RuntimeStore):
                for namespace, key_id in (
                    ("check_problems", problem),
                    ("check_requests", initial["request_id"]),
                ):
                    index = f"{scope.user_id}:{scope.assistant_id}:None:{key_id}"
                    item = fresh.store.get((namespace,), index)
                    fresh.store.delete((namespace,), index)
                    with pytest.raises(CheckCorrupt):
                        await store.confirm(scope, proposal, requests[1 - accepted])
                    with pytest.raises(CheckCorrupt):
                        await store.lookup(scope, proposal, uuid4())
                    fresh.store.put((namespace,), index, item.value)

    asyncio.run(scenario())


def test_first_decision_uses_locked_wait_and_clock(reopen):
    async def scenario():
        async with reopen() as left, reopen() as right:
            # PG에서는 주입 시계 대신 DB 시각으로 판단해야 한다.
            now = datetime.now(UTC) - timedelta(hours=1)
            a, b = CheckStore(left, lambda: now), CheckStore(right, lambda: now)
            owner = Scope(user_id=uuid4(), assistant_id=uuid4())
            proposal, request, run = uuid4(), uuid4(), uuid4()
            check = {
                "scope": owner.model_dump(mode="json"),
                "run_id": str(run),
                "task_id": str(uuid4()),
                "request_id": str(request),
                "proposal_id": str(proposal),
                "problem_key": uuid4().hex + uuid4().hex,
                "version": 1,
                "transition_id": str(uuid4()),
                "candidate": {"candidate_version": 1},
                "approval_notice": {"status": "pending"},
            }
            after_lock = now + timedelta(minutes=1)
            approval = {
                "approval_id": str(uuid4()),
                "status": "pending",
                "expires_at": (now + timedelta(hours=2)).isoformat(),
            }
            wait = {"check": check, "waiting": True, "approval": approval}
            await a.reserve(owner, proposal, request, run, wait, now + timedelta(days=1))

            next_check = dict(check, version=2, transition_id=str(uuid4()), approval_notice=None)
            accepted = {
                "check": next_check,
                "waiting": False,
                "approval": dict(approval, status="approved"),
            }
            refused = {"closed_check": dict(next_check, transition_id=str(uuid4()))}
            with pytest.raises(CheckConflict):
                await a.commit_check_transition(
                    run, dict(wait, check=dict(check, candidate={})), lambda _: pytest.fail()
                )
            for wrong in (
                dict(accepted, approval=dict(accepted["approval"], expires_at=None)),
                dict(accepted, check=dict(next_check, candidate={})),
                dict(accepted, check=dict(next_check, version=3)),
            ):
                with pytest.raises(CheckConflict):
                    await a.commit_check_transition(run, wait, lambda _, wrong=wrong: wrong)
            assert await b.body(run) == wait

            calls = []

            def decide(at):
                calls.append(at)
                return accepted

            def reject(at):
                calls.append(at)
                return refused

            async with left.check_lock:
                race = asyncio.gather(
                    a.commit_check_transition(run, wait, decide),
                    b.commit_check_transition(run, wait, reject),
                    return_exceptions=True,
                )
                await asyncio.sleep(0)
                if not isinstance(left.store, RuntimeStore):
                    now = after_lock
            results = await race
            assert len(calls) == 1 and calls[0] >= after_lock
            winner = await b.body(run)
            assert winner in (accepted, refused)
            assert results.count(winner) == 1
            assert isinstance(results[1 - results.index(winner)], CheckConflict)

    asyncio.run(scenario())


async def _prepared(store, key, until, *, owner=None):
    owner = owner or Scope(user_id=uuid4(), assistant_id=uuid4())
    proposal, request, run, operation = uuid4(), uuid4(), uuid4(), uuid4()
    check = {
        "scope": owner.model_dump(mode="json"),
        "run_id": str(run),
        "task_id": str(uuid4()),
        "request_id": str(request),
        "proposal_id": str(proposal),
        "version": 1,
        "transition_id": str(uuid4()),
        "problem_key": uuid4().hex + uuid4().hex,
        "basis_digest": uuid4().hex + uuid4().hex,
        "selection": {"target_key": key},
        "grant": {
            "phone": {
                "operation_id": str(operation),
                "requirements": {"dial_before": until.isoformat()},
            },
            "calendar": {"send_before": until.isoformat()},
        },
        "execution": {"cancelled": False},
    }
    record = {"check": check, "view_version": 2, "waiting": False}
    await store.reserve(owner, proposal, request, run, record, until)
    return run, operation, record


def _progress(record, **changes):
    old = record["check"]
    check = dict(
        old,
        version=old["version"] + 1,
        transition_id=str(uuid4()),
        execution=dict(old["execution"], **changes),
    )
    return dict(record, check=check)


def test_one_entry_per_target_and_verified_alternative(reopen):
    async def scenario():
        now = datetime.now(UTC)
        until = now + timedelta(days=1)
        scene = CheckExample()
        key = identify_target(scene.scope, scene.target.refs)
        async with reopen() as left, reopen() as right:
            a, b = CheckStore(left, lambda: now), CheckStore(right, lambda: now)
            first = await _prepared(a, key, until, owner=scene.scope)
            second = await _prepared(b, key, until, owner=scene.scope)

            async def enter(store, prepared, previous=None, complete=True):
                run, op, record = prepared
                target = record["check"]["selection"]["target_key"]
                return await store.save_execution(
                    run,
                    record["check"]["version"],
                    lambda at: _progress(
                        record,
                        phone={"action": {"operation_id": str(op)}, "entered_at": at.isoformat()},
                    ),
                    target=TargetChange(target, op, until, "entered", previous, complete),
                )

            with pytest.raises(CheckConflict):
                await enter(a, first, complete=False)
            if not isinstance(left.store, RuntimeStore):
                # 실행 소유자가 같아도 최초 접수·근거 연결이 손상되면 진입하지 않는다.
                value = first[2]["check"]
                receipt_key = f"{check_store._owner(scene.scope)}:{value['proposal_id']}"
                original = left.store.get(check_store._PROPOSALS, receipt_key).value
                left.store.put(
                    check_store._PROPOSALS, receipt_key, dict(original, problem_key="0" * 64)
                )
                with pytest.raises(CheckCorrupt):
                    await enter(a, first)
                left.store.put(check_store._PROPOSALS, receipt_key, original)
            # 대상 행을 먼저 썼어도 실행 행의 버전 검사가 실패하면 둘 다 되돌린다.
            run, op, record = first
            with pytest.raises(CheckConflict):
                await a.save_execution(
                    run,
                    1,
                    lambda at: _progress(
                        _progress(record),
                        phone={"action": {"operation_id": str(op)}, "entered_at": at.isoformat()},
                    ),
                    target=TargetChange(key, op, until, "entered", history_complete=True),
                )
            assert await b.body(run) == record
            race = await asyncio.gather(enter(a, first), enter(b, second), return_exceptions=True)
            winner = next(i for i, value in enumerate(race) if isinstance(value, dict))
            assert isinstance(race[1 - winner], CheckConflict)
            run, op, _ = (first, second)[winner]
            entered = race[winner]
            assert await b.body(run) == entered
            with pytest.raises(CheckConflict):
                await enter(a, (run, op, entered))
            different = identify_target(
                scene.scope, scene.target.refs.model_copy(update={"target_ref": "other"})
            )
            other = await _prepared(b, different, until, owner=scene.scope)
            await enter(b, other)
            with pytest.raises(CheckConflict):
                phone = dict(entered["check"]["execution"]["phone"], outcome="partial")
                await a.save_execution(run, 2, lambda _: _progress(entered, phone=phone))
            with pytest.raises(CheckConflict):
                await a.save_execution(
                    run,
                    2,
                    lambda _: _progress(entered),
                    target=TargetChange(key, uuid4(), until, "alternative"),
                )
            result = await a.save_execution(
                run,
                2,
                lambda _: _progress(entered),
                target=TargetChange(key, op, until, "alternative"),
            )
            # 검증한 대안도 다른 실행에 넘기거나 다른 P를 근거로 다시 열 수 없다.
            with pytest.raises(CheckConflict):
                await enter(b, (first, second)[1 - winner], previous=op)
            new_op = uuid4()
            approved = _progress(result, phone=None)
            grant = result["check"]["grant"]
            approved["check"]["grant"] = dict(
                grant, phone=dict(grant["phone"], operation_id=str(new_op))
            )
            await a.save(run, approved, 3)
            renewed = run, new_op, approved
            with pytest.raises(CheckConflict):
                await enter(a, renewed, previous=uuid4())
            changed = await enter(b, renewed, previous=op)
            cancelled = await a.save_execution(run, 5, lambda _: _progress(changed, cancelled=True))
            confirmed = await a.save_execution(
                run,
                6,
                lambda _: _progress(cancelled),
                target=TargetChange(key, new_op, until, "confirmed"),
            )
            assert (await b.ensure_target(key, until))["status"] == "confirmed"
            with pytest.raises(CheckConflict):
                await a.save_execution(
                    run,
                    7,
                    lambda _: _progress(confirmed),
                    target=TargetChange(key, new_op, until, "unknown"),
                )
            with pytest.raises(CheckConflict):
                await a.save_execution(
                    run,
                    7,
                    lambda at: _progress(
                        confirmed,
                        calendar={
                            "action": {"operation_id": str(uuid4())},
                            "entered_at": at.isoformat(),
                        },
                    ),
                )
            # 대상 기록까지 만료된 경우 빈 조회를 새 발신 허가로 해석하지 않는다.
            if isinstance(left.store, RuntimeStore):
                async with left.store.conn.connection() as conn:
                    await conn.execute(
                        "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                        (check_store._TARGETS[0], key),
                    )
            now = until
            until += timedelta(days=1)
            later = await _prepared(b, key, until, owner=scene.scope)
            with pytest.raises(CheckConflict):
                await enter(b, later, complete=False)
            assert await a.body(later[0]) == later[2]

    asyncio.run(scenario())


@pytest.mark.parametrize("ended", ["blocked", "unknown", "confirmed", "unchanged", "followup"])
def test_only_a_call_that_never_went_out_gives_way_to_a_new_approval(reopen, ended):
    """전화가 나갔거나 나갔는지 모르는 예약에는 다른 실행이 다시 걸지 못한다."""

    async def scenario():
        now = datetime.now(UTC)
        until = now + timedelta(days=1)
        scene = CheckExample()
        key = identify_target(scene.scope, scene.target.refs)
        async with reopen() as left, reopen() as right:
            a, b = CheckStore(left, lambda: now), CheckStore(right, lambda: now)

            def entering(record, op):
                return lambda at: _progress(
                    record,
                    phone={"action": {"operation_id": str(op)}, "entered_at": at.isoformat()},
                )

            async def enter(store, prepared):
                run, op, record = prepared
                target = TargetChange(key, op, until, "entered", history_complete=True)
                return await store.save_execution(run, 1, entering(record, op), target=target)

            async def settle(store, run, op, record, phase, previous=None):
                version = record["check"]["version"]
                target = TargetChange(key, op, until, phase, previous)
                return await store.save_execution(
                    run, version, lambda _: _progress(record), target=target
                )

            first = await _prepared(a, key, until, owner=scene.scope)
            others = [await _prepared(b, key, until, owner=scene.scope) for _ in range(2)]
            run, op, _ = first
            entered = await enter(a, first)
            with pytest.raises(CheckConflict):
                await enter(b, others[0])
            if ended == "followup":
                # 첫 전화에서 대안을 듣고 새로 승인했지만 두 번째 발신은 막혔다. 이미 통화한 예약이다.
                heard = await settle(a, run, op, entered, "alternative")
                again = uuid4()
                approved = _progress(heard, phone=None)
                grant = heard["check"]["grant"]
                phone = dict(grant["phone"], operation_id=str(again))
                approved["check"]["grant"] = dict(grant, phone=phone)
                await a.save(run, approved, 3)
                target = TargetChange(key, again, until, "entered", op, True)
                redial = await a.save_execution(run, 4, entering(approved, again), target=target)
                await settle(a, run, again, redial, "blocked", op)
            else:
                settled = await settle(a, run, op, entered, ended)
            if ended != "blocked":
                with pytest.raises(CheckConflict):
                    await enter(b, others[0])
                return
            # 걸지 않은 실행이 끝난 뒤 승인한 실행 가운데 하나만 건다.
            race = await asyncio.gather(
                *(enter(store, one) for store, one in zip((a, b), others, strict=True)),
                return_exceptions=True,
            )
            assert sorted(isinstance(result, CheckConflict) for result in race) == [False, True]
            guard = (await right.store.aget(check_store._TARGETS, key, refresh_ttl=False)).value
            winner = next(i for i, result in enumerate(race) if isinstance(result, dict))
            assert guard["run_id"] == str(others[winner][0]) and guard["status"] == "entered"
            # 자리를 내준 실행은 새 발신의 이력을 바꾸지 못한다.
            with pytest.raises(CheckConflict):
                await settle(a, run, op, settled, "unknown")

    asyncio.run(scenario())


def test_a_blocked_follow_up_does_not_hide_the_earlier_call():
    """추가 발신이 막혔어도 앞에서 통화한 예약이다. 남의 발신 이력으로 바뀌어 있으면 손상으로 본다."""
    blocked = SimpleNamespace(entered_at=None, evidence=SimpleNamespace(dispatch="not_sent"))
    called = SimpleNamespace(phone=SimpleNamespace(entered_at=datetime.now(UTC)))
    assert check_store._never_dialed(SimpleNamespace(phone=blocked, history=()))
    assert not check_store._never_dialed(SimpleNamespace(phone=blocked, history=(called,)))


def test_independent_approvals_of_same_reservation_dial_once_and_preserve_history(
    reopen, monkeypatch
):
    class LiveExample(CheckExample):
        def now(self):
            return datetime.now(UTC)

    anchor = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=1)
    first = LiveExample(anchor=anchor)
    second = LiveExample(anchor=anchor, scope=first.scope)
    # 같은 예약을 다른 문자와 일정 연결로 알아냈다. 별도 문제·제안이므로 접수는 각각 가능하다.
    second.basis = first.basis.model_copy(
        update={
            "proposal": first.basis.proposal.model_copy(update={"proposal_id": uuid4()}),
            "source": first.basis.source.model_copy(update={"event_id": uuid4()}),
            "problem_ref": "other-notice",
            "basis_revision": "b2",
        }
    )
    second.proposals.add(second.scope, second.basis)
    second.target = second.target.model_copy(
        update={
            "refs": second.target.refs.model_copy(update={"booking_ref": None}),
            "event": second.target.event.model_copy(
                update={"revision": "r8", "title": "예약 메모 변경"}
            ),
        }
    )
    second.resources.targets[second.basis.source.resource_id] = (second.target,)
    second.resources.events[second.account.account_id, second.target.event.event_id] = (
        second.target.event
    )
    key = identify_target(first.scope, first.target.refs)
    assert identify_target(second.scope, second.target.refs) == key
    together = asyncio.Barrier(2)
    save = CheckStore.save_execution

    async def compete(store, *args, target=None, **kwargs):
        if target and target.key == key and target.phase == "entered":
            await together.wait()
        return await save(store, *args, target=target, **kwargs)

    async def scenario():
        # 두 HTTP 대역은 기동 잠금 하나를 공유하고, 발신 거래는 별도 풀에서 경합한다.
        async with router.runtime_owner(), AsyncExitStack() as stack:
            monkeypatch.setattr(router, "runtime_owner", nullcontext)
            left, right = (
                await stack.enter_async_context(reopen()),
                await stack.enter_async_context(reopen()),
            )
            if isinstance(left.store, RuntimeStore):
                assert left.store.conn is not right.store.conn
            sessions = []
            for storage, scene in ((left, first), (right, second)):
                execution = enable_execution(scene, report=lambda _: None)
                sessions.append(
                    await stack.enter_async_context(
                        serve(
                            monkeypatch,
                            scene,
                            prepare("확인 중입니다."),
                            storage,
                            execution=execution,
                        )
                    )
                )
            jobs = []
            for scene, (client, checks) in zip((first, second), sessions, strict=True):
                response = await client.post(path(scene), json=body())
                assert response.status_code == 202
                run = checks.runs[UUID(response.json()["run_id"])]
                await run.worker
                assert run.waiting and run.check.selection.target_key == key
                assert await checks.ledger.verify_history(run.id, await checks.ledger.body(run.id))
                jobs.append((client, run))

            with monkeypatch.context() as patch:
                patch.setattr(CheckStore, "save_execution", compete)
                await asyncio.gather(*(approve(client, run) for client, run in jobs))
            assert first.phone.dial_count + second.phone.dial_count == 1
            ledger = sessions[0][1].ledger
            entries = []
            for _, run in jobs:
                saved = await ledger.body(run.id)
                assert await ledger.verify_history(run.id, saved)
                if saved["closed_check"]["execution"]["phone"]["entered_at"]:
                    entries.append((run.id, saved))
            (winner,) = entries
            run_id, record = winner
            closed = record["closed_check"]
            owner, pid = first.scope, UUID(closed["proposal_id"])
            original, alias, new = UUID(closed["request_id"]), uuid4(), uuid4()
            assert await ledger.lookup(owner, pid, alias) == run_id
            ledger.quarantined.add(run_id)
            for request in (original, alias, new):
                with pytest.raises(CheckCorrupt):
                    await ledger.lookup(owner, pid, request)
            assert await ledger.confirm(owner, pid, new) is None
            guard = (await right.store.aget(check_store._TARGETS, key, refresh_ttl=False)).value
            assert guard["run_id"] == str(run_id) and guard["status"] == "unknown"
            if not isinstance(left.store, RuntimeStore):
                left.store.put(check_store._TARGETS, key, dict(guard, operation_id=str(uuid4())))
                with pytest.raises(CheckCorrupt):
                    await ledger.verify_history(run_id, record)
                left.store.delete(check_store._TARGETS, key)
                receipt_key = f"{check_store._owner(owner)}:{original}"
                receipt = left.store.get(check_store._REQUESTS, receipt_key)
                left.store.delete(check_store._REQUESTS, receipt_key)
                gap = CheckStore(left, first.now)
                with pytest.raises(CheckCorrupt):
                    await gap.verify_history(run_id, record)
                # 실행 본문 해석 단계에서 실패해도 검증 가능한 발신 참조는 유지한다.
                damaged = CheckStore(left, first.now)
                damaged.hold_unverified_target(run_id, {"closed_check": dict(closed, version=0)})
                left.store.put(check_store._REQUESTS, receipt_key, receipt.value)
                until = first.basis.reference_until
                other, op, _ = await _prepared(ledger, key, until, owner=first.scope)
                for recovered in (gap, damaged):
                    with pytest.raises(CheckCorrupt):
                        await recovered.save_execution(
                            other,
                            1,
                            lambda _: pytest.fail(),
                            target=TargetChange(key, op, until, "entered", history_complete=True),
                        )
                left.store.put(check_store._TARGETS, key, guard)

        # 본문 정리 후에도 같은 예약의 앞선 미확인 발신은 막는다.
        async with reopen() as fresh:
            now = datetime.now(UTC) + timedelta(hours=3)
            store = CheckStore(fresh, lambda: now)
            if isinstance(fresh.store, RuntimeStore):
                async with fresh.store.conn.connection() as conn:
                    await conn.execute(
                        "UPDATE store SET expires_at=now() WHERE prefix=%s AND key=%s",
                        (RUNS[0], str(run_id)),
                    )
            assert not await store.verify_history(run_id, record)
            store.quarantined.add(run_id)
            for request in (original, alias):
                assert await store.lookup(owner, pid, request) == run_id
            with pytest.raises(CheckConflict):
                await store.lookup(owner, pid, new)
            until = now + timedelta(days=3)
            another, op, initial = await _prepared(store, key, until, owner=first.scope)
            with pytest.raises(CheckConflict):
                await store.save_execution(
                    another,
                    1,
                    lambda at: _progress(
                        initial,
                        phone={"action": {"operation_id": str(op)}, "entered_at": at.isoformat()},
                    ),
                    target=TargetChange(key, op, until, "entered", history_complete=True),
                )
            assert await store.body(another) == initial

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_suspend_marker_consumed_once_without_refresh(reopen):
    async def scenario():
        now = datetime.now(UTC)
        async with reopen() as left, reopen() as right:
            a, b = CheckStore(left, lambda: now), CheckStore(right, lambda: now)
            run, _, initial = await _prepared(a, uuid4().hex, now + timedelta(days=1))
            now += timedelta(hours=1)
            marked = await a.save_execution(
                run, 1, lambda _: _progress(initial, suspended_version=2), preserve_ttl=True
            )
            clean = _progress(marked, suspended_version=None)
            with pytest.raises(CheckConflict):
                await a.save_execution(
                    run, 2, lambda _: dict(clean, view_version=3), preserve_ttl=True
                )
            race = await asyncio.gather(
                *(
                    store.save_execution(run, 2, lambda _: clean, preserve_ttl=True)
                    for store in (a, b)
                ),
                return_exceptions=True,
            )
            assert race.count(clean) == 1 and isinstance(race[1 - race.index(clean)], CheckConflict)
            with pytest.raises(CheckConflict):
                await a.save_execution(run, 3, lambda _: _progress(clean), preserve_ttl=True)
            if not isinstance(left.store, RuntimeStore):
                now += timedelta(hours=1)
                assert await b.body(run) is None

    asyncio.run(scenario())
