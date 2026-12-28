"""발신·수정 진입을 경계로 중단해도 같은 작업이 두 번 실행되지 않는다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.contracts import ToolOutcome
from app.core import gateway
from app.runtime import check_execution, check_requests, checkpoint, runs
from app.runtime import checks as check_limits
from app.runtime.check_store import CheckStore

from .check_fakes import CheckExample
from .run_helpers import call, until
from .test_check_acceptance import serve
from .test_check_end_recovery import closed_result
from .test_check_execution import SLOT, approve, enable_execution, prepare, start, submit_approval
from .test_proposal_checks import limits_for
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


@pytest.mark.parametrize("restart", ["ready", "reconnect", "expired"])
def test_restart_before_first_entry_reconfirms_only_same_phone_and_choice(
    monkeypatch, engine, restart
):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    options = dict(source=stored(engine, scene), execution=enable_execution(scene))
    model = prepare("문의했습니다.")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            before = run.approval
            monkeypatch.setattr(run, "_approved_checkpoint", AsyncMock())
            await approve(client, run, "inquire_only")
            assert not run.check.execution.phone.entered_at
            saved = await checks.ledger.body(run.id)
            assert "model_mode" not in saved["check"] and "model_digest" not in saved["check"]
        # 이전 모의 기록은 새 제안의 서버 설정이 바뀌어도 외부로 전송하지 않는다.
        options["model_mode"] = "openai"
        ready = restart == "ready"
        options["execution"] = replace(options["execution"], ready=lambda *_: ready)
        monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.01)
        build = Mock(side_effect=AssertionError("기존 모의 실행의 모델 변경"))
        monkeypatch.setattr(gateway, "build", build)
        async with serve(monkeypatch, scene, model, storage, **options) as (_, checks):
            restored = checks.runs[run.id]
            if not ready:
                await until(lambda: restored._checking_wait)
                assert not restored.active and not restored.result and not restored.booking_view
                assert scene.phone.dial_count == 0 and model.ainvoke.await_count == 2
                if restart == "expired":
                    scene.clock = before.expires_at
                    await restored.worker
                    assert restored.closed_check.reason == "expired"
                    assert scene.phone.dial_count == 0 and model.ainvoke.await_count == 2
                    return
                # 연결이 돌아와도 첫 원본 조회가 실패할 수 있다. 같은 중단에서만 재검사한다.
                accounts = scene.resources.list_accounts

                async def delayed(owner):
                    monkeypatch.setattr(scene.resources, "list_accounts", accounts)
                    raise TimeoutError

                monkeypatch.setattr(scene.resources, "list_accounts", delayed)
                ready = True
            await restored.worker
            assert restored.waiting and restored.approval
            view = restored.view(booking_v2=True).booking_state
            assert view.latest_decision.option_id == "inquire_only"
            assert view.current.reason == "reconfirm"
            assert view.current.allowed_options == ("inquire_only",)
            assert not view.current.approval.disclosure_fields and not view.current.calendar_before
            assert restored.approval.action == before.action
            assert restored.approval.approval_id != before.approval_id
            assert restored.approval.expires_at == before.expires_at
            assert scene.phone.dial_count == 0 and model.ainvoke.await_count == 2
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            same = checks.runs[run.id]
            assert same.waiting and same.approval == restored.approval
            await approve(client, same, "inquire_only")
            state = same.closed_check.execution
            assert state.finished and scene.phone.dial_count == 1
            assert scene.resources.update_calls == 0
            assert state.history[0].decision.decision == view.latest_decision
            assert same.mode == same.closed_check.model_mode == "mock"
            build.assert_not_called()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    "stop",
    [
        "phone",
        "offline",
        "lost_marker",
        "reserved",
        "calendar",
        "after_report",
        "after_request",
        "lost_ack",
        "missing_reference",
    ],
)
def test_restart_recovers_entered_action_without_duplicate_send(monkeypatch, stop):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "마쳤습니다.")
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        paused = asyncio.Event()
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            with monkeypatch.context() as patch:
                provider, method = {
                    "calendar": (check_execution, "invoke_calendar"),
                    "reserved": (check_execution, "verify_calendar"),
                    "after_report": (check_execution.CheckExecution, "_record_phone"),
                    "missing_reference": (check_execution.CheckExecution, "_record_phone"),
                    "after_request": (check_execution, "verify_calendar"),
                    "lost_ack": (check_execution, "verify_calendar"),
                }.get(stop, (scene.phone, "invoke"))
                dispatch = getattr(provider, method)

                async def pause_after(*args, **kwargs):
                    await dispatch(*args, **kwargs)
                    paused.set()
                    await asyncio.Event().wait()

                patch.setattr(provider, method, pause_after)
                decision = {
                    "approval_id": str(run.approval.approval_id),
                    "approve": True,
                    "option_id": "confirm_within_limits",
                }
                assert (
                    await client.post(f"/api/runs/{run.id}/decision", json=decision)
                ).status_code == 200
                await asyncio.wait_for(paused.wait(), 3)
                assert scene.phone.dial_count == 1
        assert run.check.execution.suspended_version == run.check.version
        calls = model.ainvoke.await_count
        if stop in ("lost_marker", "after_report", "after_request"):
            # 정상 중단 뒤 첫 복원이 실행 자리를 기다리는 동안 취소 저장 직전에 끊긴다.
            with monkeypatch.context() as patch:
                patch.setattr(runs, "MAX_ACTIVE", 1)
                slot = runs.run_capacity().reserve()
                try:
                    async with serve(patch, scene, model, storage, execution=execution) as (
                        client,
                        checks,
                    ):
                        spent = checks.runs[run.id]
                        assert not spent._slot.is_set()
                        assert not spent.check.execution.suspended_version
                        assert spent.check.version == run.check.version + 1
                        assert spent.view_version == run.view_version
                        save = AsyncMock(side_effect=TimeoutError)
                        patch.setattr(checks.ledger, "save_execution", save)
                        assert (await client.post(f"/api/runs/{run.id}/cancel")).status_code == 503
                        save.assert_awaited_once()
                        assert not spent.check.execution.cancelled
                finally:
                    runs.run_capacity().release(slot)
        if stop == "missing_reference":
            limits = limits_for(scene).model_copy(update={"disclosures": ()})
            async with serve(
                monkeypatch, scene, model, storage, execution=execution, limits=limits
            ) as (_, checks):
                closed = await closed_result(checks, run)
                assert closed.reason == "unverified" and closed.status == "partial_failed"
                assert closed.booking_result.outcome == "CONFIRMED"
                assert run.id not in checks.runs and model.ainvoke.await_count == calls
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
                recover.assert_not_awaited()
            return
        if stop == "lost_ack":
            # 표식 소진이 실제 저장됐어도 직접 성공 응답을 받지 못하면 쓰기를 재개하지 않는다.
            write = CheckStore.save_execution

            async def lose_marker(*args, **kwargs):
                saved = await write(*args, **kwargs)
                if kwargs.get("preserve_ttl"):
                    raise TimeoutError
                return saved

            monkeypatch.setattr(CheckStore, "save_execution", lose_marker)
        if stop == "offline":
            # 복원 중 종료 저장도 실패했다. 발신 기한이 지나도 첫 정리에서 입력을 잃으면 안 된다.
            scene.clock = scene.dial_before
            save = CheckStore.save

            async def delay_close(ledger, run_id, record, version):
                if "closed_check" in record:
                    raise TimeoutError
                return await save(ledger, run_id, record, version)

            monkeypatch.setattr(CheckStore, "save", delay_close)
        # 새 실행을 받을 수 없어도 이미 진입한 전화는 원래 작업 ID로만 대조한다.
        restored = None if stop == "offline" else execution
        async with serve(monkeypatch, scene, model, storage, execution=restored) as (_, checks):
            readonly = stop in (
                "offline",
                "lost_marker",
                "after_report",
                "after_request",
                "lost_ack",
            )
            if stop == "offline":
                closing = checks.runs[run.id]
                assert closing._pending_end and closing._retry and not closing._slot
                assert (
                    checks.providers.inputs(scene.scope, closing.check.proposal_id).phone
                    is scene.phone
                )
                monkeypatch.setattr(CheckStore, "save", save)
                await closing._commit_end()
            if readonly:
                assert run.id not in checks.runs
            else:
                await checks.runs[run.id].worker
            closed = await closed_result(checks, run)
            state = closed.execution
            assert state.finished and state.phone.evidence.effect == "rescheduled"
            assert scene.phone.dial_count == 1
            assert recover.await_count == int(stop in ("phone", "offline", "lost_marker"))
            if stop in ("reserved", "after_request", "lost_ack"):
                assert not run.check.execution.calendar.entered_at
                assert run.check.execution.calendar.action == state.calendar.action
            if readonly:
                assert state.blocked == "unclean_restart"
                assert not (state.calendar and state.calendar.entered_at)
                assert scene.resources.update_calls == 0 and model.ainvoke.await_count == calls
                assert closed.status == "partial_failed"
                assert closed.booking_result.outcome == "CONFIRMED"
                assert closed.booking_result.calendar == "failed"
                assert "중단" in closed.booking_result.summary
            else:
                assert state.calendar.outcome == ToolOutcome.SUCCEEDED
                assert scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_last_phone_read_and_binding_must_keep_current_evidence(monkeypatch):
    async def scenario(stage, patch):
        scene = CheckExample()
        if stage in ("read", "bind"):
            scene.resources.valid_until = scene.now() + timedelta(minutes=5)
        provider = enable_execution(scene)
        invoke = AsyncMock(wraps=scene.phone.invoke)
        recover = AsyncMock(wraps=scene.phone.recover)
        patch.setattr(scene.phone, "invoke", invoke)
        patch.setattr(scene.phone, "recover", recover)

        def bind(*args, **kwargs):
            bound = provider.bind(*args, **kwargs)
            if stage == "bind":
                scene.clock = scene.resources.valid_until
            elif stage == "revoked":
                scene.permissions = ()
            return bound

        execution = replace(provider, bind=Mock(side_effect=bind))
        async with serve(
            patch, scene, prepare("확인"), checkpoint.memory_storage(), execution=execution
        ) as (client, checks):
            run = await start(client, checks, scene)
            approval_until = run.approval.expires_at
            current = check_execution.CheckExecution._current_entry

            async def final_read(engine):
                if stage == "hung":
                    await asyncio.Event().wait()
                result = await current(engine)
                if stage in ("read", "approval_only"):
                    scene.clock = approval_until
                return result

            patch.setattr(check_execution.CheckExecution, "_current_entry", final_read)
            if stage == "hung":
                patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.1)
            option = "inquire_only" if stage == "approval_only" else "confirm_within_limits"
            await approve(client, run, option)
            closed = run.closed_check
            assert run._slot is None and closed.execution.phone.entered_at
            assert scene.now() < scene.dial_before and not closed.recheck
            assert scene.resources.update_calls == 0
            recover.assert_not_called()
            if stage == "approval_only":
                # 결정은 이미 유효하게 저장됐고 대상 근거와 발신 기한은 남아 있다.
                invoke.assert_awaited_once()
                assert scene.phone.dial_count == 1 and closed.status == "completed"
            else:
                assert execution.bind.call_count == int(stage in ("bind", "revoked"))
                invoke.assert_not_called()
                assert closed.execution.phone.dispatch == "not_sent"
                scene.assert_read_only()

    for stage in ("read", "hung", "bind", "revoked", "approval_only"):
        with monkeypatch.context() as patch:
            asyncio.run(asyncio.wait_for(scenario(stage, patch), 5))


def test_lost_invoke_response_uses_only_the_original_phone(monkeypatch):
    async def scenario(error):
        scene = CheckExample()
        execution = enable_execution(scene)
        invoke = scene.phone.invoke
        recover = AsyncMock(wraps=scene.phone.recover)

        async def lost(action, *, gate):
            await invoke(action, gate=gate)
            raise error("lost response")

        monkeypatch.setattr(scene.phone, "invoke", lost)
        monkeypatch.setattr(scene.phone, "recover", recover)
        async with serve(
            monkeypatch,
            scene,
            prepare("문의 완료"),
            checkpoint.memory_storage(),
            execution=execution,
        ) as (client, checks):
            run = await start(client, checks, scene)
            operation_id = run.approval.action.operation_id
            await approve(client, run, "inquire_only")
            recover.assert_awaited_once()
            assert recover.await_args.args[0].operation_id == operation_id
            assert run.closed_check.booking_result.outcome == "ANSWERED"
            assert run.closed_check.status == "completed" and not run.closed_check.recheck
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    for error in (httpx.ReadError, RuntimeError):
        asyncio.run(asyncio.wait_for(scenario(error), 5))


def test_hung_reads_after_dispatch_release_slot_without_repeating_effects(monkeypatch):
    async def scenario(stage, patch):
        scene = CheckExample()
        execution = enable_execution(scene)
        invoke = scene.phone.invoke
        model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")

        async def hung(*args, **kwargs):
            await asyncio.Event().wait()

        pending = AsyncMock(side_effect=hung)

        async def sent(action, *, gate):
            result = await invoke(action, gate=gate)
            patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.03)
            if stage == "recover_account":
                patch.setattr(scene.resources, "list_accounts", pending)
                patch.setattr(scene.phone, "recover", AsyncMock())
                raise httpx.ReadError("lost response")
            if stage == "recover":
                patch.setattr(scene.phone, "recover", pending)
                raise RuntimeError("lost response")
            if stage == "before_write":
                patch.setattr(scene.resources, "list_accounts", pending)
            if stage == "after_write":
                # 읽기 제한보다 느린 쓰기도 완료한 뒤 원본 검증만 중단한다.
                update = scene.resources.update_guarded

                async def slow_write(*args, **kwargs):
                    await asyncio.sleep(0.06)
                    return await update(*args, **kwargs)

                patch.setattr(scene.resources, "update_guarded", slow_write)
                patch.setattr(scene.resources, "verify", pending)
            return result

        patch.setattr(scene.phone, "invoke", sent)
        async with serve(patch, scene, model, checkpoint.memory_storage(), execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await approve(client, run)
            pending.assert_awaited_once()
            assert run._slot is None and scene.phone.dial_count == 1
            assert scene.resources.update_calls == int(stage == "after_write")
            closed = run.closed_check
            if stage in ("recover", "recover_account"):
                assert closed.booking_result.outcome == "UNKNOWN"
                assert closed.recheck.kind == "phone"
                if stage == "recover_account":
                    scene.phone.recover.assert_not_awaited()
            else:
                assert closed.status == "partial_failed"
                assert closed.booking_result.outcome == "CONFIRMED"
                if stage == "before_write":
                    assert closed.booking_result.calendar == "failed" and not closed.recheck
                else:
                    assert closed.booking_result.calendar == "unknown"
                    assert closed.recheck.kind == "calendar"

    for stage in ("recover_account", "recover", "before_write", "after_write"):
        with monkeypatch.context() as patch:
            asyncio.run(asyncio.wait_for(scenario(stage, patch), 5))


def test_lost_phone_result_write_keeps_entry_for_query_without_new_change(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "마쳤습니다.")
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            write = checks.ledger.save_execution

            async def unavailable(*args, target=None, **kwargs):
                if target and target.phase == "confirmed":
                    raise TimeoutError
                return await write(*args, target=target, **kwargs)

            monkeypatch.setattr(checks.ledger, "save_execution", unavailable)
            await approve(client, run)
            assert not run.result and not run.closed_check
            assert run.check.execution.phone.entered_at and not run.check.execution.phone.evidence
            assert scene.phone.dial_count == 1
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (_, checks):
            assert run.id not in checks.runs and model.ainvoke.await_count == 2
            state = (await closed_result(checks, run)).execution
            assert state.finished and state.phone.evidence.effect == "rescheduled"
            assert recover.await_count == scene.phone.dial_count == 1
            assert state.calendar is None and scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_unacknowledged_entry_can_only_read_the_original_phone(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare(
        [call("update_booking_calendar", "write", **SLOT)], "결과를 확인하지 못했습니다."
    )
    recover = AsyncMock(wraps=scene.phone.recover)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            write = checks.ledger.save_execution

            async def lost_ack(*args, target=None, **kwargs):
                saved = await write(*args, target=target, **kwargs)
                if target and target.phase == "entered":
                    raise TimeoutError
                return saved

            monkeypatch.setattr(checks.ledger, "save_execution", lost_ack)
            await approve(client, run)
            state = run.closed_check.execution
            assert state.finished and state.phone.entered_at
            assert state.phone.outcome == ToolOutcome.UNKNOWN
            recover.assert_awaited_once()
            assert recover.await_args.args[0].operation_id == state.phone.action.operation_id
            assert scene.phone.dial_count == scene.resources.update_calls == 0
            assert state.calendar is None

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    ("point", "status", "dials", "updates"),
    [
        ("entry", "failed", 0, 0),
        ("phone", "partial_failed", 1, 0),
        ("calendar", "completed", 1, 1),
        ("cancel", "cancelled", 1, 0),
    ],
)
def test_execution_commit_and_first_read_lost_recover_in_process(
    monkeypatch, point, status, dials, updates
):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    monkeypatch.setattr(check_requests, "RECHECK_SECONDS", 0.01)
    sent = asyncio.Event()
    invoke = scene.phone.invoke

    async def hold(action, *, gate):
        await invoke(action, gate=gate)
        sent.set()
        await asyncio.Future()

    if point == "cancel":
        monkeypatch.setattr(scene.phone, "invoke", hold)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            write, read = checks.ledger.save_execution, checks.ledger.body
            lost = None
            offline = True

            async def lose_ack(*args, **kwargs):
                nonlocal lost
                body = await write(*args, **kwargs)
                state = body["check"]["execution"]
                if (
                    lost is None
                    and {
                        "entry": state["phone"]["entered_at"],
                        "phone": state["phone"]["observed_at"],
                        "calendar": (state["calendar"] or {}).get("observed_at"),
                        "cancel": state["cancelled"],
                    }[point]
                ):
                    lost = body
                    raise TimeoutError
                return body

            async def unavailable(run_id):
                if lost and offline:
                    raise ConnectionError
                return await read(run_id)

            monkeypatch.setattr(checks.ledger, "save_execution", lose_ack)
            monkeypatch.setattr(checks.ledger, "body", unavailable)
            await submit_approval(client, run)
            if point == "cancel":
                await sent.wait()
                assert (await client.post(address + "/cancel")).status_code == 503
            await asyncio.gather(run.worker, return_exceptions=True)
            await until(lambda: run._slot is None)
            assert lost and run._pending_execution_write[1] == lost
            assert run.check.version + 1 == lost["check"]["version"]
            assert not run.active and not run.result
            assert (await client.get(address)).status_code == 503
            calls = model.ainvoke.await_count
            offline = False
            # 앱 조회나 서버 재기동 없이 같은 전이와 같은 작업만 대조한다.
            await until(lambda: run.result)
            closed = await closed_result(checks, run)
            assert closed.status == status and not run._pending_execution_write
            assert closed.execution.cancelled == (point == "cancel")
            assert (
                str(closed.execution.phone.action.operation_id)
                == lost["check"]["execution"]["phone"]["action"]["operation_id"]
            )
            assert closed.booking_result.outcome == ("UNKNOWN" if not dials else "CONFIRMED")
            view = await client.get(address)
            assert view.status_code == 200 and view.json()["status"] == status
            assert (await client.post(address + "/cancel")).json() == view.json()
            assert (scene.phone.dial_count, scene.resources.update_calls) == (dials, updates)
            assert model.ainvoke.await_count == calls

    asyncio.run(asyncio.wait_for(scenario(), 10))
