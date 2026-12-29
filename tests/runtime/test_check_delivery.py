"""승인·결과 알림과 원래 제안 해결의 인계는 실행과 독립적으로 복구한다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from app.contracts.booking import CallEvidence
from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import HandoffKey
from app.runtime import check_delivery, checkpoint
from app.runtime.check_delivery import CheckDelivery, DeliveryProviders
from app.runtime.check_execution import resolve_action_ref
from app.runtime.check_state import ClosedCheck
from mocks.proactivity import FakeNotificationHandoff

from .check_fakes import CheckExample, Pause
from .run_helpers import call, until
from .test_check_acceptance import body, path, serve
from .test_check_execution import SLOT, approve, enable_execution, prepare, start
from .test_proposal_checks import limits_for, proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def _handoff(scene, updates=False):
    service = FakeNotificationHandoff(
        now=scene.now, lookup_until=scene.now() + timedelta(hours=3), supports_updates=updates
    )
    service.submit = AsyncMock(wraps=service.submit)
    service.lookup = AsyncMock(wraps=service.lookup)
    return service


def test_new_approval_handoff_does_not_wait_for_slow_restored_read(monkeypatch):
    scene, other = CheckExample(), CheckExample()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    model = prepare(
        [call("inspect_booking", "target"), call("check_availability", "free")], [proposal()]
    )

    async def scenario():
        async with serve(
            monkeypatch, scene, model, checkpoint.memory_storage(), other_scene=other
        ) as (client, checks):
            first = await start(client, checks, scene)
            first._checking_wait = True
            pause, verify = Pause(), checks.verify_candidate

            async def delayed(run, *args, **kwargs):
                if run is first:
                    await pause()
                return await verify(run, *args, **kwargs)

            monkeypatch.setattr(checks, "verify_candidate", delayed)
            checks.delivery = CheckDelivery(checks, provider)
            checks.delivery.start()
            async with pause:
                response = await client.post(path(other), json=body(), headers={"other": "1"})
                assert response.status_code == 202
                (second,) = (run for run in checks.runs.values() if run is not first)
                await second.worker
                async with asyncio.timeout(2):
                    await until(lambda: bool(service.accepted))
                key = HandoffKey(kind="approval", reference_id=second.approval.approval_id)
                assert service.accepted == [(other.scope, key)]
            await until(lambda: len(service.accepted) == 2)
            assert service.accepted[-1] == (
                scene.scope,
                HandoffKey(kind="approval", reference_id=first.approval.approval_id),
            )
            assert service.submit.await_count == 2
            scene.assert_read_only()
            other.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_claimed_approval_can_only_retry_proven_nonacceptance(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    limits = limits_for(scene)
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())

    async def scenario():
        async with serve(monkeypatch, scene, prepare(), storage, limits=limits) as (client, checks):
            run = await start(client, checks, scene)
            first = await checks.ledger.body(run.id)
            delivery = CheckDelivery(checks, provider)
            service.next_status = "not_accepted"
            await asyncio.gather(delivery.drain_once(), delivery.drain_once())
            assert not service.accepted and service.submit.await_count == 1
            scene.clock += timedelta(seconds=10)
            # 제공자는 접수했지만 Runtime에 영수증이 돌아오기 전에 서버가 중단된다.
            accepted = asyncio.Event()

            async def interrupted(*args, **kwargs):
                await FakeNotificationHandoff.submit(service, *args, **kwargs)
                accepted.set()
                await asyncio.Future()

            service.submit.side_effect = interrupted
            delivery.start()
            await accepted.wait()
            await delivery.close()
            assert await checks.ledger.body(run.id) == first
            assert service.submit.await_count == 2
            key = HandoffKey(kind="approval", reference_id=run.approval.approval_id)
            assert service.accepted == [(scene.scope, key)]
            service.lookup.reset_mock()
            service.submit.side_effect = None
            scene.clock += timedelta(seconds=10)

        async with serve(monkeypatch, scene, prepare(), storage, limits=limits) as (_, checks):
            # 응답이 유실된 접수는 재제출용 권한 조회 없이 같은 키만 대조한다.
            read = AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(scene.resources, "list_accounts", read)
            await CheckDelivery(checks, provider).drain_once()
            read.assert_not_awaited()
            service.lookup.assert_awaited_with(scene.scope, key)
            assert service.submit.await_count == 2
            assert checks.runs[run.id].waiting
            provider.resolve.assert_not_awaited()
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_one_unready_read_does_not_lose_the_approval_wakeup(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    monkeypatch.setattr(check_delivery, "_RETRY", timedelta(seconds=0.1))
    unavailable = False

    def ready(owner, proposal_id):
        nonlocal unavailable
        if unavailable:
            unavailable = False
            return False
        return True

    async def scenario():
        nonlocal unavailable
        execution = replace(enable_execution(scene), ready=ready)
        async with serve(monkeypatch, scene, prepare(), storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            key = HandoffKey(kind="approval", reference_id=run.approval.approval_id)
            delivery = CheckDelivery(checks, provider)
            unavailable = True
            delivery.start()
            try:
                # 다른 요청이나 앱 조회 없이도 같은 승인 인계가 다시 예약돼야 한다.
                await until(lambda: bool(service.accepted))
                assert not unavailable and service.accepted == [(scene.scope, key)]
                service.submit.assert_awaited_once()
                scene.assert_read_only()
            finally:
                await delivery.close()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("cause", ["revoked", "permission", "retry"])
def test_approval_revalidates_permission_before_each_submission(monkeypatch, cause):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())

    async def scenario():
        async with serve(monkeypatch, scene, prepare(), storage) as (client, checks):
            run = await start(client, checks, scene)
            delivery = CheckDelivery(checks, provider)
            (job,) = delivery._requests(run.id, await checks.ledger.body(run.id))

            async def delayed_read():
                before = await storage.store.aget(check_delivery._ATTEMPTS, job.key)
                with monkeypatch.context() as patch:
                    slow = AsyncMock(side_effect=TimeoutError)
                    patch.setattr(scene.resources, "list_accounts", slow)
                    await delivery.drain_once()
                    assert run.waiting and run._checking_wait
                    assert await storage.store.aget(check_delivery._ATTEMPTS, job.key) == before

            if cause == "retry":
                await delayed_read()
                service.next_status = "not_accepted"
                await delivery.drain_once()
                scene.clock += timedelta(seconds=10)
                await delayed_read()
            else:
                # 최초 제출은 이전 조회 장애나 대기 목록 재검사가 없어도 원본을 확인한다.
                assert not run._checking_wait
            if cause == "revoked":
                scene.resources.revoked.add(scene.account.account_id)
            else:
                scene.permissions = ()
            await delivery.drain_once()
            assert run.closed_check and not run.closed_check.resolve
            assert run.closed_check.reason == ("access_revoked" if cause == "revoked" else "stale")
            assert not service.accepted and service.submit.await_count == int(cause == "retry")
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_rejection_while_verifying_first_handoff_discards_the_approval(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())

    async def scenario():
        async with serve(monkeypatch, scene, prepare(), storage) as (client, checks):
            run = await start(client, checks, scene)
            delivery = CheckDelivery(checks, provider)
            pause, verify = Pause(), checks.verify_candidate

            async def delayed(*args, **kwargs):
                result = await verify(*args, **kwargs)
                await pause()
                return result

            monkeypatch.setattr(checks, "verify_candidate", delayed)
            delivering = asyncio.create_task(delivery.drain_once())
            async with pause:
                reject = {"approval_id": str(run.approval.approval_id), "approve": False}
                response = await client.post(f"/api/runs/{run.id}/decision", json=reject)
                assert response.status_code == 200
            await delivering
            assert run.closed_check.reason == "rejected"
            service.submit.assert_not_awaited()
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_failed_decision_wakes_approval_retry_skipped_during_submission(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    service.next_status = "not_accepted"
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    monkeypatch.setattr(check_delivery, "_RETRY", timedelta(seconds=0.1))

    async def scenario():
        async with serve(monkeypatch, scene, prepare(), storage, delivery=provider) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await until(lambda: checks.delivery._retry)
            skipped = asyncio.Event()
            drain, verify = checks.delivery.drain_once, checks.verify_candidate

            async def overlap():
                await drain()
                if run._submission:
                    skipped.set()

            async def unavailable(*args, **kwargs):
                if run._submission:
                    scene.clock += timedelta(seconds=10)
                    await skipped.wait()
                    raise ResourceReadError("unavailable")
                return await verify(*args, **kwargs)

            monkeypatch.setattr(checks.delivery, "drain_once", overlap)
            monkeypatch.setattr(checks, "verify_candidate", unavailable)
            key = HandoffKey(kind="approval", reference_id=run.approval.approval_id)
            decision = {
                "approval_id": str(key.reference_id),
                "approve": True,
                "option_id": "confirm_within_limits",
            }
            response = await client.post(f"/api/runs/{run.id}/decision", json=decision)
            assert response.status_code == 503 and skipped.is_set()
            await until(lambda: bool(service.accepted))
            assert service.accepted == [(scene.scope, key)] and service.submit.await_count == 2
            assert run.waiting and not run.check.decision
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_lifespan_hands_off_references_and_resolves_only_original_proposal(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    source = stored(engine, scene)
    provider = DeliveryProviders.with_store(handoff=service, store=source.store)
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "마쳤습니다.")
    options = dict(delivery=provider, source=source, execution=execution)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            await until(lambda: len(service.accepted) == 1)
            assert service.accepted[0] == (
                scene.scope,
                HandoffKey(kind="approval", reference_id=run.approval.approval_id),
            )
            pid = scene.basis.proposal.proposal_id
            assert source.store.get_proposal(scene.scope, pid).resolved_at is None
            service.lose_next_reply = True
            await approve(client, run)
            await until(lambda: source.store.get_proposal(scene.scope, pid).resolved_at is not None)
            await until(lambda: len(service.accepted) == 2)
            key = HandoffKey(kind="result", reference_id=run.id, result_version=1)
            assert service.accepted[1] == (scene.scope, key)
            push = service.submit.await_args.args[1]
            assert set(push.model_dump()) == {"kind", "reference_id", "expires_at"}
            calls = model.ainvoke.await_count

        async with serve(monkeypatch, scene, model, storage, **options) as (_, checks):
            await until(lambda: service.lookup.await_count > 0)
            service.lookup.assert_awaited_with(scene.scope, key)
            await checks.delivery.drain_once()
            assert service.submit.await_count == 2
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 12))


@pytest.mark.parametrize(
    "status,updates,expected",
    [
        ("not_accepted", False, [2]),
        ("accepted", False, [1]),
        ("accepted", True, [1, 2]),
    ],
)
def test_older_uncertain_receipt_blocks_new_result_until_lookup(
    monkeypatch, status, updates, expected
):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene, updates)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    execution = enable_execution(scene, report=lambda _: None)
    model = prepare("문의 결과를 확인하지 못했어요.")
    # v1을 인계한 뒤의 순서만 본다. 통화가 끝나기를 기다리는 시간은 없앤다.
    monkeypatch.setattr(check_delivery, "_CALL_LIMIT", timedelta())

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            delivery = CheckDelivery(checks, provider)
            await approve(client, run, "inquire_only")
            service.next_status = "unknown"
            await delivery.drain_once()
            first = ClosedCheck.model_validate((await checks.ledger.body(run.id))["closed_check"])
            key = HandoffKey(kind="result", reference_id=run.id, result_version=1)

            # v1의 인계 응답을 받기 전에 원래 문의의 뒤늦은 보고로 v2가 된다.
            action = resolve_action_ref(
                first.execution, checks.providers.inputs(scene.scope, first.proposal_id)
            )
            report = CallEvidence.model_validate(
                scene.raw["inquiry_report"] | {"operation_id": action.operation_id}
            )
            scene.clock = first.recheck.next_at
            scene.phone.publish(action, report)
            await checks.rechecks.drain_once()
            latest = ClosedCheck.model_validate((await checks.ledger.body(run.id))["closed_check"])
            assert latest.result_version == 2 and latest.booking_result.outcome == "ANSWERED"
            assert not latest.resolve
            await delivery.drain_once()
            assert not service.accepted and service.submit.await_count == 1
            service.lookup.assert_awaited_with(scene.scope, key)
            service.settle(scene.scope, key, status, attempt=1)
            # v1 조회 하나가 뒤늦게 돌아와도 v2의 접수 여부는 독립적으로 대조해야 한다.
            held, release = asyncio.Event(), asyncio.Event()

            async def delayed(*args, **kwargs):
                reply = await FakeNotificationHandoff.lookup(service, *args, **kwargs)
                held.set()
                await release.wait()
                return reply

            service.lookup.side_effect = delayed
            old_lookup = asyncio.create_task(delivery.drain_once())
            await held.wait()
            service.lookup.side_effect = None
            await delivery.drain_once()
            service.next_status = "unknown"
            await asyncio.gather(delivery.drain_once(), delivery.drain_once())
            release.set()
            await old_lookup
            if 2 in expected:
                v2 = key.model_copy(update={"result_version": 2})
                service.settle(scene.scope, v2, "accepted", attempt=1)
                service.lookup.reset_mock()
                await delivery.drain_once()
                service.lookup.assert_awaited_once_with(scene.scope, v2)
            assert service.submit.await_count == 1 + (2 in expected)
            assert [k.result_version for _, k in service.accepted] == expected
            assert (await checks.ledger.body(run.id))["closed_check"] == latest.model_dump(
                mode="json"
            )
            provider.resolve.assert_not_awaited()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("reply", ["accepted", "lost", "unread"])
@pytest.mark.parametrize("ending", ["report", "exhausted", "stalled"])
def test_result_of_a_run_closed_during_the_call_is_handed_off_once_after_it(
    monkeypatch, ending, reply
):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene, updates=True)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    # 통화를 기다리지 않는 구성이다. 기다리던 서버가 재시작한 실행도 같은 기록으로 닫힌다.
    execution = enable_execution(scene, report=lambda _: None)
    model = prepare("문의 결과를 확인하지 못했어요.")
    invoke, recover = scene.phone.invoke, scene.phone.recover

    async def lose_reply(action, *, gate):
        await invoke(action, gate=gate)
        raise TimeoutError

    async def fail_once(action):
        monkeypatch.setattr(scene.phone, "recover", recover)
        raise TimeoutError

    # 발신 응답을 잃고 곧바로 대조해도 통화는 아직 진행 중이다. 대조까지 실패해도 같다.
    if reply != "accepted":
        monkeypatch.setattr(scene.phone, "invoke", lose_reply)
    if reply == "unread":
        monkeypatch.setattr(scene.phone, "recover", fail_once)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            delivery = CheckDelivery(checks, provider)
            await approve(client, run, "inquire_only")

            async def closed():
                return ClosedCheck.model_validate(
                    (await checks.ledger.body(run.id))["closed_check"]
                )

            first = await closed()
            assert first.booking_result.outcome == "UNKNOWN" and not first.recheck.stopped
            await delivery.drain_once()
            # 벨이 울리는 동안에는 실패한 결과를 알리지 않고 다음 차례에 다시 본다.
            service.submit.assert_not_awaited()
            assert delivery._retry

            if ending == "stalled":
                # 재조회가 이어지지 않아도 결과 알림이 사라지지는 않는다.
                scene.clock = first.execution.phone.entered_at + timedelta(minutes=10)
            elif ending == "report":
                action = resolve_action_ref(
                    first.execution, checks.providers.inputs(scene.scope, first.proposal_id)
                )
                report = scene.raw["inquiry_report"] | {"operation_id": action.operation_id}
                scene.clock = first.recheck.next_at
                scene.phone.publish(action, CallEvidence.model_validate(report))
                await checks.rechecks.drain_once()
            else:
                while not (job := (await closed()).recheck).stopped:
                    scene.clock = max(scene.clock, job.next_at)
                    await checks.rechecks.drain_once()
            latest = await closed()
            for _ in range(2):
                await delivery.drain_once()
            told = "ANSWERED" if ending == "report" else "UNKNOWN"
            assert latest.booking_result.outcome == told
            key = HandoffKey(
                kind="result", reference_id=run.id, result_version=latest.result_version
            )
            assert service.accepted == [(scene.scope, key)]
            assert scene.phone.dial_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_restored_wait_retries_evidence_without_opening_app(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    monkeypatch.setattr(check_delivery, "_RETRY", timedelta(seconds=0.1))

    async def scenario():
        model = prepare()
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            run = await start(client, checks, scene)
            key = HandoffKey(kind="approval", reference_id=run.approval.approval_id)
        original = scene.resources.list_accounts

        async def unavailable(*args, **kwargs):
            if offline.await_count == 1:
                raise TimeoutError
            raise ResourceReadError("unavailable")

        offline = AsyncMock(side_effect=unavailable)
        monkeypatch.setattr(scene.resources, "list_accounts", offline)
        async with serve(monkeypatch, scene, model, storage, delivery=provider) as (_, checks):
            await until(lambda: offline.await_count >= 2)
            assert checks.runs[run.id]._checking_wait and not service.accepted
            monkeypatch.setattr(scene.resources, "list_accounts", original)
            await until(lambda: bool(service.accepted))
            assert service.accepted == [(scene.scope, key)]
            assert service.submit.await_count == 1 and model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_conflicting_terminal_record_is_not_published_or_replayed(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    service = _handoff(scene)
    provider = DeliveryProviders(handoff=service, resolve=AsyncMock())
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "마쳤습니다.")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await approve(client, run)
            closed = await checks.ledger.body(run.id)
            calls = model.ainvoke.await_count

        key = str(run.id)
        mixed = closed | {"terminal": "cancelled"}
        await storage.store.aput(checkpoint.RUNS, key, mixed)
        async with serve(
            monkeypatch, scene, model, storage, execution=execution, delivery=provider
        ) as (client, checks):
            assert run.id not in checks.runs
            assert (await client.get(f"/api/runs/{key}")).status_code == 503
            assert (await client.get(f"/api/runs/{key}", headers={"other": "1"})).status_code == 404
            await checks.delivery.drain_once()
            assert (await storage.store.aget(checkpoint.RUNS, key)).value == mixed
            assert not service.accepted and model.ainvoke.await_count == calls
            provider.resolve.assert_not_awaited()
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))
