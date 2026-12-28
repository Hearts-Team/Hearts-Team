"""제안 확인부터 승인된 변경까지 서버의 가상 제공자로 연결한다."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import ToolMessage

from app.contracts import ToolOutcome
from app.contracts.booking import CallEvidence
from app.contracts.proactivity import HandoffKey
from app.runtime import AgentRuntime, checkpoint, runs
from app.runtime.check_delivery import CheckDelivery, DeliveryProviders
from app.runtime.check_execution import CheckExecution
from mocks.check_fixtures import enable_execution
from mocks.proactivity import FakeNotificationHandoff

from .check_fakes import CheckExample, Pause
from .run_helpers import call, script
from .test_check_acceptance import body, path, serve
from .test_proposal_checks import proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored

SLOT = {"start": "2030-04-12T11:00:00+09:00", "end": "2030-04-12T11:30:00+09:00"}


def prepare(*replies):
    return script(
        [call("inspect_booking", "target"), call("check_availability", "free")],
        [proposal()],
        *replies,
    )


async def start(client, checks, scene):
    assert (await client.post(path(scene), json=body())).status_code == 202
    (run,) = checks.runs.values()
    await run.worker
    assert run.waiting and run.approval
    scene.assert_read_only()
    return run


async def submit_approval(client, run, option="confirm_within_limits"):
    decision = {"approval_id": str(run.approval.approval_id), "approve": True, "option_id": option}
    assert (await client.post(f"/api/runs/{run.id}/decision", json=decision)).status_code == 200


async def approve(client, run, option="confirm_within_limits"):
    await submit_approval(client, run, option)
    await run.worker


@pytest.mark.parametrize("change", ["expired", "revoked"])
def test_phone_checks_live_conditions_after_contact_lookup(monkeypatch, change):
    scene = CheckExample()
    until = scene.now() + timedelta(seconds=10)
    scene.basis = scene.basis.model_copy(update={"history_complete_until": until})
    scene.proposals.add(scene.scope, scene.basis)
    execution = enable_execution(scene, report=lambda _: None)
    resolve = scene.resources.resolve_contact
    pause = Pause()

    async def delayed(*args):
        contact = await resolve(*args)
        await pause()
        return contact

    monkeypatch.setattr(scene.resources, "resolve_contact", delayed)

    async def scenario():
        async with serve(
            monkeypatch, scene, prepare("확인"), checkpoint.memory_storage(), execution=execution
        ) as (client, checks):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            async with pause:
                if change == "expired":
                    scene.clock = until
                else:
                    scene.permissions = ()
            await run.worker
            closed = run.closed_check
            assert scene.now() < scene.dial_before
            assert closed and closed.status == "failed" and not closed.recheck
            assert closed.execution.phone.dispatch == "not_sent"
            assert closed.execution.phone.reads == 0 and not closed.execution.calendar
            assert scene.phone.dial_count == scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_cancel_retry_recovers_dispatched_phone_without_starting_calendar(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    sent = asyncio.Event()
    invoke = scene.phone.invoke
    recover = AsyncMock(wraps=scene.phone.recover)

    async def hold_response(action, *, gate):
        # 발신부에는 최종 보고가 있지만 그래프는 아직 결과를 받지 못했다.
        result = await invoke(action, gate=gate)
        sent.set()
        await asyncio.Event().wait()
        return result

    monkeypatch.setattr(scene.phone, "invoke", hold_response)
    monkeypatch.setattr(scene.phone, "recover", recover)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            operation_id = run.approval.action.operation_id
            address = f"/api/runs/{run.id}"
            decision = {
                "approval_id": str(run.approval.approval_id),
                "approve": True,
                "option_id": "confirm_within_limits",
            }
            assert (await client.post(address + "/decision", json=decision)).status_code == 200
            await sent.wait()
            with monkeypatch.context() as patch:
                patch.setattr(checks.ledger, "save_execution", AsyncMock(side_effect=TimeoutError))
                assert (await client.post(address + "/cancel")).status_code == 503
            assert "closed_check" not in await checks.ledger.body(run.id)
            retry = await client.post(address + "/cancel")
            assert retry.status_code == 200 and retry.json()["status"] == "cancelled"
            closed = (await checks.ledger.body(run.id))["closed_check"]["execution"]
            evidence = CallEvidence.model_validate(closed["phone"]["evidence"])
            assert closed["cancelled"] and evidence.effect == "rescheduled"
            recover.assert_awaited_once()
            assert recover.await_args.args[0].operation_id == evidence.operation_id == operation_id
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            assert model.ainvoke.await_count == 2

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_saved_decision_executes_one_call_and_one_requested_calendar_change(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    # 빈 시간부터 조회해도 된다. 예약 대상을 확인하기 전의 확정 제안은 거부해야 한다.
    model = script(
        [call("check_availability", "free")],
        [call("propose_booking", "early", option="confirm_within_limits")],
        [call("inspect_booking", "target")],
        [proposal()],
        [call("inspect_booking", "inspect_again")],
        [
            call("update_booking_calendar", "write", **SLOT),
            call("update_booking_calendar", "parallel", **SLOT),
        ],
        [call("update_booking_calendar", "repeat", **SLOT)],
        "확인한 작업을 정리합니다.",
    )

    async def scenario():
        async with serve(
            monkeypatch, scene, model, storage, source=stored(engine, scene), execution=execution
        ) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            assert run.check.call_id == "proposal"
            operation_id = run.approval.action.operation_id
            await approve(client, run)
            closed = run.closed_check
            assert closed.status == "completed" and not closed.missing
            assert closed.booking_result.outcome == "CONFIRMED"
            assert closed.booking_result.calendar == "updated"
            result = closed.execution
            assert result.finished and result.phone.evidence.operation_id == operation_id
            assert result.phone.evidence.effect == "rescheduled"
            assert result.calendar.call_id == "write"
            assert result.calendar.outcome == ToolOutcome.SUCCEEDED
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert scene.resources.verify_calls == 1
            saved = json.dumps(await checks.ledger.body(run.id), ensure_ascii=False)
            assert all(d.value_ref not in saved for d in scene.confirm.disclosures)
            assert scene.target.destination not in saved
            event = scene.resources.events[scene.account.account_id, scene.target.refs.event_id]
            assert event.window.model_dump(mode="json") == SLOT
            # 승인 원본·연락처·정보 참조는 모델에게 전달하지 않는다.
            messages = model.ainvoke.await_args.args[0]
            replies = [m for m in messages if isinstance(m, ToolMessage)]
            for call_id in ("early", "proposal", "inspect_again", "write", "parallel", "repeat"):
                assert sum(m.tool_call_id == call_id for m in replies) == 1
            for hidden in ("virtual-only", scene.target.destination, "synthetic-1"):
                assert hidden not in str(messages)

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("lose_first_read", [False, True])
def test_calendar_transport_error_rechecks_only_original_change(monkeypatch, lose_first_read):
    scene = CheckExample()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "완료")
    update, verify = scene.resources.update_guarded, scene.resources.verify

    async def lost_reply(action, **kwargs):
        await update(action, **kwargs)
        raise httpx.ReadError("일정 적용 후 응답 유실")

    async def check_original(action):
        proof = await verify(action)
        if lose_first_read and scene.resources.verify_calls <= 2:
            raise httpx.ReadTimeout("최초 검증과 종료 후 첫 검증의 응답 유실")
        return proof

    send = AsyncMock(side_effect=lost_reply)
    monkeypatch.setattr(scene.resources, "update_guarded", send)
    monkeypatch.setattr(scene.resources, "verify", check_original)

    async def scenario():
        async with serve(
            monkeypatch, scene, model, checkpoint.memory_storage(), execution=execution
        ) as (client, checks):
            run = await start(client, checks, scene)
            await approve(client, run)
            closed = run.closed_check
            assert closed and closed.booking_result.outcome == "CONFIRMED"
            step = closed.execution.calendar
            assert step.dispatch == "unknown" and step.reads == 1
            if lose_first_read:
                assert closed.status == "partial_failed"
                assert closed.booking_result.calendar == "unknown"
                assert closed.recheck.operation_id == step.action.operation_id
                scene.clock = closed.recheck.next_at
                await checks.rechecks.drain_once()
                # HTTP 읽기 시간 초과 후에도 저장 선점 만료가 아닌 원래 재조회 간격을 따른다.
                assert scene.resources.verify_calls == 2
                scene.clock += timedelta(seconds=step.recheck.min_interval_seconds)
                await checks.rechecks.drain_once()
            else:
                assert closed.status == "completed" and not closed.recheck
            view = (await client.get(f"/api/runs/{run.id}")).json()
            assert view["status"] == "completed" and view["booking_result"]["calendar"] == "updated"
            service = FakeNotificationHandoff(now=scene.now, lookup_until=scene.calendar_before)
            delivery = DeliveryProviders(handoff=service, resolve=scene.proposals.resolve)
            await CheckDelivery(checks, delivery).drain_once()
            version = 2 if lose_first_read else 1
            key = HandoffKey(kind="result", reference_id=run.id, result_version=version)
            assert service.accepted == [(scene.scope, key)]
            send.assert_awaited_once()
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert scene.resources.verify_calls == (3 if lose_first_read else 1)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_offer_requires_room_for_the_promised_followup(monkeypatch):
    # 조회 두 건과 제안까지 모델 2회, 도구 3회. 경계에서 문의와 일정 변경을 구분한다.
    async def scenario(models, tools, option, allowed):
        scene = CheckExample()
        inquiry = option == "inquire_only"
        model = script(
            [call("inspect_booking", "target"), call("check_availability", "free")],
            [proposal(option)],
            *([] if inquiry else [[call("update_booking_calendar", "write", **SLOT)]]),
            "확인했습니다.",
        )
        monkeypatch.setattr(
            runs,
            "AgentRuntime",
            partial(AgentRuntime, max_model_calls=models, max_tool_calls=tools),
        )
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            execution=enable_execution(scene),
        ) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            scene.assert_read_only()
            if not allowed:
                assert run.closed_check.reason == "followup_limit" and not run.approval
                assert (await client.get("/api/pending")).json() == []
                assert "처리 한도" in run.closed_check.result.message
                assert not run.closed_check.resolve and model.ainvoke.await_count == 2
                return
            await approve(client, run, option)
            assert run.closed_check.status == "completed"
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == int(not inquiry)

    async def boundaries():
        await scenario(4, 3, "confirm_within_limits", False)
        await scenario(3, 4, "confirm_within_limits", False)
        await scenario(4, 4, "confirm_within_limits", True)
        await scenario(3, 3, "inquire_only", True)

    asyncio.run(asyncio.wait_for(boundaries(), 10))


def test_question_cannot_stall_the_confirmed_change(monkeypatch):
    scene = CheckExample()
    model = prepare(
        [call("ask_user", "question", question="추가 질문", candidate_refs=[])],
        [call("update_booking_calendar", "write", **SLOT)],
        "완료",
    )
    publish = scene.phone.publish

    def delayed(*args, **kwargs):
        scene.clock = scene.calendar_before - timedelta(minutes=5)
        return publish(*args, **kwargs)

    monkeypatch.setattr(scene.phone, "publish", delayed)

    async def scenario():
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            execution=enable_execution(scene),
        ) as (client, checks):
            run = await start(client, checks, scene)
            await approve(client, run)
            assert not run.waiting and not run.pending_question
            assert (
                run.closed_check.status == "completed" and run.closed_check.execution.repair_entered
            )
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert not any("event: clarification" in event for event in run.events)

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_last_calendar_call_is_reserved_even_when_model_asks_for_other_tools(monkeypatch):
    inspect = AsyncMock(side_effect=AssertionError("일정 반영 기회로 재조회"))
    monkeypatch.setattr(CheckExecution, "inspect", inspect)

    async def scenario(models, tools, attempts, completed):
        scene = CheckExample()
        model = prepare(attempts, [call("update_booking_calendar", "write", **SLOT)], "완료")
        monkeypatch.setattr(
            runs,
            "AgentRuntime",
            partial(AgentRuntime, max_model_calls=models, max_tool_calls=tools),
        )
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            execution=enable_execution(scene),
        ) as (client, checks):
            run = await start(client, checks, scene)
            # 승인 뒤 첫 판단에 노출된 명세만 본다. 대역은 명세를 어기는 요청도 반환한다.
            first_after_approval = model.bind_tools.call_count
            await approve(client, run)
            offered = model.bind_tools.call_args_list[first_after_approval].args[0]
            assert {tool.name for tool in offered} == {"update_booking_calendar"}
            assert "다시 조회" not in model.ainvoke.await_args_list[2].args[0][1].text
            inspect.assert_not_awaited()
            assert scene.phone.dial_count == 1 and not run.pending_question
            assert scene.resources.update_calls == int(completed)
            assert run.closed_check.status == ("completed" if completed else "partial_failed")
            assert run.closed_check.execution.repair_entered == completed
            assert model.ainvoke.await_count == (5 if completed else 3)
            if completed:
                assert run.closed_check.execution.calendar.call_id == "write"

    async def boundaries():
        read = call("inspect_booking", "extra")
        await scenario(5, 4, [read], True)
        await scenario(5, 4, [call("ask_user", "question"), read], True)
        # 모델 호출이 한 번만 더 남으면 새 쓰기와 결과 확인을 모두 처리할 수 없다.
        await scenario(4, 6, [read], False)

    asyncio.run(asyncio.wait_for(boundaries(), 10))


@pytest.mark.parametrize("option", ["confirm_within_limits", "inquire_only"])
def test_no_calendar_without_model_request_or_with_inquiry_only(monkeypatch, option):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    inquiry = option == "inquire_only"
    # 문의에서는 임의의 쓰기를 요청한다. 확정에서는 보완 기회를 받아도 쓰기를 요청하지 않는다.
    claim = "예약과 캘린더를 모두 변경했습니다."
    model = prepare(
        [call("update_booking_calendar", "blocked", **SLOT)] if inquiry else claim, claim
    )

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await approve(client, run, option)
            result = run.closed_check.execution
            assert result.finished and result.calendar is None
            assert result.phone.evidence.effect == ("unknown" if inquiry else "rescheduled")
            assert result.repair_entered == (not inquiry)
            assert model.ainvoke.await_count == 4
            tools = {tool.name for tool in model.bind_tools.call_args.args[0]}
            expected = {"inspect_booking"}
            if not inquiry:
                expected.add("update_booking_calendar")
            assert tools == expected
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            detail = await client.get(f"/api/runs/{run.id}")
            # 둘 다 쓰기 0회지만, 확정 후 약속한 일정 반영을 빠뜨리면 부분 실패다.
            assert run.closed_check.missing == (() if inquiry else ("calendar",))
            assert detail.json()["status"] == ("completed" if inquiry else "partial_failed")
            booking = detail.json()["booking_result"]
            assert booking["outcome"] == ("ANSWERED" if inquiry else "CONFIRMED")
            assert booking["calendar"] == ("not_requested" if inquiry else "failed")
            assert "모두 변경했습니다" not in detail.text

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    ("stage", "stop"),
    [
        ("claim", "cancel"),
        ("claim", "expire"),
        ("connector", "cancel"),
        ("connector", "expire"),
        ("connector", "offline"),
    ],
)
def test_stop_between_calendar_claim_and_actual_send(monkeypatch, stage, stop):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    ready = True
    execution = replace(enable_execution(scene), ready=lambda owner, pid: ready)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "모두 변경했습니다.")
    pause = Pause()
    claim = execution.store.try_claim

    async def blocked_claim(action):
        result = await claim(action)
        if stage == "claim":
            # 선점은 됐지만 호출자가 응답을 받지 못하면 미전송으로 단정할 수 없다.
            await pause()
        return result

    async def before_send():
        # 중단 신호가 도착해도 내부 조회를 마치는 커넥터가 송신 직전 다시 검사한다.
        try:
            await pause()
        except asyncio.CancelledError:
            return

    claimed = AsyncMock(side_effect=blocked_claim)
    update = AsyncMock(wraps=scene.resources.update_guarded)
    monkeypatch.setattr(execution.store, "try_claim", claimed)
    monkeypatch.setattr(scene.resources, "update_guarded", update)
    if stage == "connector":
        scene.resources.before_send = before_send

    async def scenario():
        nonlocal ready
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            async with pause:
                if stop == "cancel":
                    response = await client.post(f"/api/runs/{run.id}/cancel")
                    assert response.status_code == 200
                elif stop == "offline":
                    ready = False
                else:
                    scene.clock = run.check.execution.grant.calendar.send_before
            if stop != "cancel":
                await run.worker
            closed = run.closed_check
            step = closed.execution.calendar
            assert closed.status == ("cancelled" if stop == "cancel" else "partial_failed")
            assert closed.booking_result.outcome == "CONFIRMED"
            if stage == "claim" and stop == "cancel":
                assert closed.booking_result.calendar == "unknown" and closed.recheck
                scene.clock = closed.recheck.next_at
                await checks.rechecks.drain_once()
                saved = (await checks.ledger.body(run.id))["closed_check"]
                assert saved["booking_result"]["calendar"] == "unknown"
            else:
                assert step.dispatch == "not_sent" and not closed.recheck
                assert closed.booking_result.calendar == "failed"
            claimed.assert_awaited_once_with(step.action)
            assert update.await_count == int(stage == "connector")
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 10))
