"""닫힌 실행에서 같은 통화·일정의 읽기만 허용한다."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.contracts.booking import CallEvidence
from app.contracts.operations import ResourceReadError
from app.runtime import check_execution, check_rechecks, checkpoint
from app.runtime.check_execution import resolve_action_ref
from app.runtime.check_requests import ProposalRegistry
from app.runtime.check_state import ClosedCheck

from .check_fakes import EXAMPLES, CheckExample, Pause
from .run_helpers import call, until
from .test_check_acceptance import serve
from .test_check_execution import SLOT, approve, enable_execution, prepare, start, submit_approval
from .test_proposal_checks import limits_for
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


async def closed_result(checks, run):
    return ClosedCheck.model_validate((await checks.ledger.body(run.id))["closed_check"])


def test_urgent_rechecks_do_not_wait_for_another_run(monkeypatch):
    scene = CheckExample()
    monkeypatch.setattr(check_rechecks, "_MAX_READS", 2)
    queue = check_rechecks.CheckRechecks(SimpleNamespace(providers=SimpleNamespace(now=scene.now)))
    slow, other, last, urgent = [uuid4() for _ in range(4)]
    blocked, second = Pause(), Pause()
    starts = []

    def add(run_id, seconds):
        job = SimpleNamespace(
            kind="phone",
            stopped=None,
            lease_until=None,
            next_at=scene.now(),
            until=scene.now() + timedelta(seconds=seconds),
        )
        queue.watch(
            SimpleNamespace(run_id=run_id, scope=scene.scope, proposal_id=run_id, recheck=job)
        )

    async def read(run_id):
        starts.append(run_id)
        if run_id == slow:
            await blocked()
        elif run_id == other:
            await second()
            raise ConnectionError

    async def scenario():
        monkeypatch.setattr(queue, "_read", read)
        add(last, 90)
        add(other, 60)
        add(slow, 30)
        queue.start()
        try:
            async with blocked:
                async with second:
                    assert starts == [slow, other]
                    assert queue.retained_proposals(scene.now()) == {
                        (scene.scope, pid) for pid in (slow, other, last)
                    }
                    add(urgent, 10)
                # 한 건은 계속 멈춰 있고 다른 건은 실패해도 새 마감을 먼저 처리한다.
                await until(lambda: last in starts)
                assert starts == [slow, other, urgent, last]
                assert other in queue._due
        finally:
            await queue.close()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_calendar_full_interval_after_restart_never_repeats_write(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "반영했습니다.")
    options = dict(source=stored(engine, scene), execution=execution, limits=limits_for(scene))
    scene.resources.lose_response = True
    verify = scene.resources.verify

    async def incomplete(action):
        scene.resources.incomplete = True
        return await verify(action)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            with monkeypatch.context() as patch:
                patch.setattr(scene.resources, "verify", incomplete)
                await approve(client, run)
            first = await closed_result(checks, run)
            assert first.status == "partial_failed" and first.booking_result.calendar == "unknown"
            assert first.recheck.kind == "calendar" and first.recheck.attempts == 1
            assert first.recheck.operation_id == first.execution.calendar.action.operation_id
            assert first.result_version == 1 and not first.cleanup_pending
            calls = model.ainvoke.await_count
        # 실행권 저장소가 없는 기동에서는 결과만 보여 주고 일정 조회 횟수는 보존한다.
        offline = options | {"execution": None}
        async with serve(monkeypatch, scene, model, storage, **offline) as (client, checks):
            assert (await client.get(address)).json()["booking_result"]["calendar"] == "unknown"
            assert run.id not in checks.rechecks._due
            assert (await closed_result(checks, run)).recheck == first.recheck
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            assert (await client.get(address)).json()["result_version"] == 1
            assert (await client.get(address, headers={"other": "1"})).status_code == 404
            scene.clock = first.recheck.next_at
            await checks.rechecks.drain_once()
            still = await closed_result(checks, run)
            assert still.recheck.attempts == 2 and still.result_version == 1
            assert still.view_version == first.view_version
            scene.resources.incomplete = False
            scene.clock = still.recheck.next_at
            # DB에는 반영됐지만 마지막 쓰기 응답이 끊긴 경우도 같은 결과를 채택한다.
            update = checks.ledger.update_closed

            async def lost_ack(*args, **kwargs):
                value = await update(*args, **kwargs)
                if value.result_version == 2:
                    raise TimeoutError
                return value

            monkeypatch.setattr(checks.ledger, "update_closed", lost_ack)
            await checks.rechecks.drain_once()
            latest = await closed_result(checks, run)
            assert latest.recheck.stopped == "verified"
            assert latest.result_version == 2 and latest.view_version == first.view_version + 1
            assert latest.expires_at == first.expires_at and latest.closure_id == first.closure_id
            assert latest.booking_result.calendar == "updated" and latest.status == "completed"
            checks.runs[run.id] = run  # 예전 메모리 결과가 남아 있어도 최신 저장을 우선한다.
            view = (await client.get(address)).json()
            assert view["result_version"] == 2 and view["message"] == latest.booking_result.summary
            assert view["result_preview"] == latest.result_preview.model_dump(mode="json")
            assert (await client.post(address + "/cancel")).json() == view
            events = await client.get(address + "/events", headers={"Last-Event-ID": "1"})
            assert events.text.count("event: result") == 1
            assert json.loads(events.text.split("data: ")[1]) == view
            checks.runs.pop(run.id)
            await checks.rechecks.drain_once()
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert scene.resources.verify_calls == 3
            scene.clock = first.expires_at
            assert (await client.get(address)).status_code == 404

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_late_call_reconciles_original_target_without_calendar_or_model(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene, report=lambda _: None)
    model = prepare("다 처리했어요.")
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            readers = [run.stream(0, booking_v2=True) for _ in range(3)]
            for reader in readers:
                async for chunk in reader:
                    if "event: approval" in chunk:
                        break
                else:
                    pytest.fail("승인 이벤트가 없습니다.")
            await approve(client, run)
            first = await closed_result(checks, run)
            assert first.booking_result.outcome == "UNKNOWN" and not first.resolve
            calls = model.ainvoke.await_count
            inputs = checks.providers.inputs(scene.scope, first.proposal_id)
            action = resolve_action_ref(first.execution, inputs)
            raw = json.loads((EXAMPLES / "dental-evidence.json").read_text())["report"]
            raw.update(operation_id=action.operation_id, confirmed_at=scene.now())
            scene.clock = first.recheck.next_at
            scene.phone.publish(action, CallEvidence.model_validate(raw))
            # 조회 자체는 원본 대조를 시작하지 않는다.
            assert (await client.get(f"/api/runs/{run.id}")).json()["result_version"] == 1
            recover.assert_not_called()
            # 재기동 직후 같은 입력이 아직 등록되지 않았다. 재조회 시도를 소비하지 않는다.
            registry = ProposalRegistry()
            monkeypatch.setattr(
                checks, "providers", replace(checks.providers, inputs=registry.lookup)
            )
            await checks.rechecks.drain_once()
            assert (await closed_result(checks, run)).recheck == first.recheck
            recover.assert_not_called()
            registry.register(scene.scope, first.proposal_id, inputs)
            scene.clock += timedelta(seconds=2)
            await asyncio.gather(checks.rechecks.drain_once(), checks.rechecks.drain_once())
            latest = await closed_result(checks, run)
            assert latest.result_version == 2 and latest.resolve
            assert (
                latest.status == "partial_failed" and latest.booking_result.outcome == "CONFIRMED"
            )
            assert latest.booking_result.calendar == "failed" and latest.execution.calendar is None
            assert latest.recheck.stopped == "verified"
            scene.clock += timedelta(seconds=40)
            await checks.rechecks.drain_once()
            # v1에서 멈췄던 구독도 마지막 이벤트 직전에 원본과 보관 기한을 대조한다.
            view = (await client.get(f"/api/runs/{run.id}")).json()
            (event,) = [e async for e in readers[0] if e.startswith("event: result")]
            assert json.loads(event.split("data: ")[1]) == view and view["result_version"] == 2
            with monkeypatch.context() as patch:
                patch.setattr(checks.ledger, "body", AsyncMock(side_effect=TimeoutError))
                assert not [e async for e in readers[1]]
            scene.clock = latest.expires_at
            assert not [e async for e in readers[2]]
            recover.assert_awaited_once_with(action)
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cancelled_provider_keeps_original_report_and_recheck_after_restart(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene, report=lambda _: None)
    model = prepare("통화 결과를 기다리고 있어요.")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await approve(client, run)
            first = await closed_result(checks, run)
            inputs = checks.providers.inputs(scene.scope, first.proposal_id)
            action = resolve_action_ref(first.execution, inputs)
            calls = model.ainvoke.await_count

        registry = ProposalRegistry(capacity=1)
        async with serve(
            monkeypatch, scene, model, storage, registry=registry, execution=execution
        ) as (_, checks):
            with pytest.raises(ResourceReadError, match="unavailable"):
                registry.register(scene.scope, uuid4(), inputs)
            registry.register(scene.scope, first.proposal_id, inputs)
            scene.clock = scene.dial_before + timedelta(seconds=1)
            with monkeypatch.context() as patch:
                patch.setattr(scene.phone, "recover", AsyncMock(side_effect=asyncio.CancelledError))
                await checks.rechecks.drain_once()
            claimed = (await closed_result(checks, run)).recheck
            assert claimed.attempts == 1 and claimed.lease_until
            registry.collect()
            assert registry.lookup(scene.scope, first.proposal_id) is inputs
            scene.phone.publish(
                action,
                CallEvidence.model_validate(
                    scene.raw["report"] | {"operation_id": action.operation_id}
                ),
            )
            scene.clock = claimed.lease_until - timedelta(seconds=1)
            await checks.rechecks.drain_once()
            assert (await closed_result(checks, run)).recheck == claimed
            scene.clock = claimed.lease_until
            await checks.rechecks.drain_once()
            latest = await closed_result(checks, run)
            assert latest.recheck.stopped == "verified" and latest.recheck.attempts == 2
            assert latest.result_version == 2 and latest.booking_result.outcome == "CONFIRMED"
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            assert model.ainvoke.await_count == calls

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_optional_pending_read_respects_stop_deadline_permission_and_interval(monkeypatch):
    async def scenario(change):
        scene = CheckExample()
        execution = replace(
            enable_execution(scene, report=lambda _: None), recheck_pending_before_close=True
        )
        model = prepare("최종 보고를 확인하지 못했어요.")
        storage = checkpoint.memory_storage()
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            # 이미 기한이 지난 종료 후 재조회와 종료 전 1회의 관측을 구분한다.
            await checks.rechecks.close()
            pause = Pause()
            original = scene.phone.recover
            save = checks.ledger.save_execution

            async def wait(seconds):
                assert not run.active
                if change == "cancel":
                    await pause()
                scene.clock += timedelta(seconds=seconds)
                if change == "expire":

                    async def expire(*args, **kwargs):
                        scene.clock = run.check.execution.phone.recheck.available_until
                        return await save(*args, **kwargs)

                    monkeypatch.setattr(checks.ledger, "save_execution", expire)

            async def delayed(action):
                scene.clock += timedelta(seconds=3)
                if change == "revoke":
                    report = scene.raw["report"] | {
                        "operation_id": action.operation_id,
                        "confirmed_at": scene.now(),
                    }
                    scene.phone.publish(action, CallEvidence.model_validate(report))
                    scene.permissions = ()
                return await original(action)

            recover = AsyncMock(side_effect=delayed)
            monkeypatch.setattr(check_execution, "sleep", wait)
            monkeypatch.setattr(scene.phone, "recover", recover)
            if change == "cancel":
                await submit_approval(client, run)
                async with pause:
                    assert (await client.post(f"/api/runs/{run.id}/cancel")).status_code == 200
            else:
                await approve(client, run)
            closed = await closed_result(checks, run)
            assert closed.booking_result.outcome == "UNKNOWN" and not closed.execution.calendar
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            if change == "revoke":
                assert closed.execution.blocked == "phone_unverified" and not closed.recheck
                recover.assert_awaited_once()
            elif change == "slow":
                recover.assert_awaited_once()
                policy = closed.execution.phone.recheck
                assert closed.recheck.attempts == 1
                assert closed.recheck.next_at == scene.now() + timedelta(
                    seconds=policy.min_interval_seconds
                )
            else:
                assert closed.recheck.attempts == 0
                assert (closed.status == "cancelled") == (change == "cancel")
                recover.assert_not_awaited()

    for change in ("cancel", "expire", "revoke", "slow"):
        asyncio.run(asyncio.wait_for(scenario(change), 5))


def test_input_errors_follow_the_original_recheck_policy(monkeypatch):
    async def scenario(code, stopped):
        scene = CheckExample()
        execution = enable_execution(scene, report=lambda _: None)
        model = prepare("결과를 확인하지 못했어요.")
        async with serve(
            monkeypatch, scene, model, checkpoint.memory_storage(), execution=execution
        ) as (client, checks):
            run = await start(client, checks, scene)
            await approve(client, run)
            first = await closed_result(checks, run)
            recover = AsyncMock(wraps=scene.phone.recover)
            monkeypatch.setattr(scene.phone, "recover", recover)
            # 연결 장애는 대조 횟수를 소비하고 최소 조회 간격을 지켜야 한다.
            transient = ResourceReadError("unavailable") if code == "revoked" else RuntimeError()
            inputs = Mock(side_effect=[transient, ResourceReadError(code)])
            monkeypatch.setattr(checks, "providers", replace(checks.providers, inputs=inputs))
            scene.clock = first.recheck.next_at
            await checks.rechecks.drain_once()
            retry = (await closed_result(checks, run)).recheck
            assert retry.attempts == 1 and not retry.stopped and not retry.attempt_id
            assert retry.next_at == scene.now() + timedelta(
                seconds=first.execution.phone.recheck.min_interval_seconds
            )
            scene.clock = retry.next_at
            await checks.rechecks.drain_once()
            last = await closed_result(checks, run)
            assert last.recheck.stopped == stopped and last.recheck.attempts == 2
            assert last.result == first.result and last.result_version == first.result_version
            checks.rechecks.watch(last)
            assert run.id not in checks.rechecks._due
            assert inputs.call_count == 2 and scene.phone.dial_count == 1
            recover.assert_not_called()

    for code, stopped in (("revoked", "revoked"), ("not_found", "conflict")):
        asyncio.run(asyncio.wait_for(scenario(code, stopped), 5))


def test_interrupted_lookup_waits_for_lease_then_stops_on_revocation(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene, report=lambda _: None)
    options = dict(execution=execution, limits=limits_for(scene))
    model = prepare("통화 결과를 확인하지 못했어요.")
    reading = asyncio.Event()

    async def lost_read(action):
        reading.set()
        await asyncio.Future()

    recover = AsyncMock(side_effect=lost_read)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            await approve(client, run)
            first = await closed_result(checks, run)
        # 서버 기동만으로 재조회를 시작한다. 클라이언트 요청 없이 선점 직후 중단한다.
        scene.clock = first.recheck.next_at
        # 발신 실행부가 빠져도 원래 통화의 보고는 읽을 수 있다.
        options["execution"] = None
        async with serve(monkeypatch, scene, model, storage, **options) as (_, checks):
            await reading.wait()
            claimed = await closed_result(checks, run)
            assert claimed.recheck.attempt_id and claimed.recheck.attempts == 1
        scene.clock += timedelta(seconds=1)
        async with serve(monkeypatch, scene, model, storage, **options) as (_, checks):
            await checks.rechecks.drain_once()
            assert await closed_result(checks, run) == claimed
            scene.resources.revoked.add(scene.account.account_id)
            scene.clock = claimed.recheck.lease_until
            await checks.rechecks.drain_once()
            stopped = await closed_result(checks, run)
            assert stopped.recheck.stopped == "revoked" and not stopped.recheck.attempt_id
            assert stopped.result_version == 1 and stopped.result == first.result
            assert stopped.expires_at == first.expires_at and not stopped.resolve
            recover.assert_awaited_once()
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("seconds_before", [1, 0, None])
def test_cancel_before_late_report_never_starts_calendar(monkeypatch, seconds_before):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene, report=lambda _: None)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "변경했습니다.")
    sent = Pause()
    invoke = scene.phone.invoke

    async def pending(action, *, gate):
        response = await invoke(action, gate=gate)
        await sent()
        return response

    monkeypatch.setattr(scene.phone, "invoke", pending)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            target = run.check.selection.target_key
            address = f"/api/runs/{run.id}"
            await submit_approval(client, run)
            async with sent:
                assert (await client.post(address + "/cancel")).status_code == 200
            first = await closed_result(checks, run)
            assert first.status == "cancelled" and first.booking_result.outcome == "UNKNOWN"
            assert first.execution.cancelled and first.recheck.kind == "phone"
            action = resolve_action_ref(
                first.execution, checks.providers.inputs(scene.scope, first.proposal_id)
            )
            # 통화는 이미 시작했다. 보고가 늦어도 실제 확정 시각만 기한과 대조한다.
            confirmed = (
                scene.dial_before - timedelta(seconds=seconds_before)
                if seconds_before is not None
                else None
            )
            report = CallEvidence.model_validate(
                scene.raw["report"]
                | {"operation_id": action.operation_id, "confirmed_at": confirmed}
            )
            scene.clock = scene.dial_before + timedelta(minutes=1)
            scene.phone.publish(action, report)
            await checks.rechecks.drain_once()
            latest = await closed_result(checks, run)
            assert (
                latest.status == "cancelled" and latest.result_version == first.result_version + 1
            )
            assert latest.execution.calendar is None and latest.recheck.stopped == "verified"
            assert model.ainvoke.await_count == 2
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            guard = await checks.ledger.ensure_target(target, first.execution.target_until)
            assert guard["operation_id"] == str(action.operation_id)
            if seconds_before:
                assert latest.booking_result.outcome == "CONFIRMED" and latest.resolve
                assert latest.booking_result.calendar == "failed" and guard["status"] == "confirmed"
            else:
                assert latest.booking_result.outcome == "UNKNOWN" and not latest.resolve
                assert guard["status"] == "unknown" and "기한" in latest.result.message

    asyncio.run(asyncio.wait_for(scenario(), 10))
