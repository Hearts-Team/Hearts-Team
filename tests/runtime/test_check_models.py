"""접수 때 고른 경로의 복구와 모델 장애 시 승인·결과의 경계를 확인한다."""

import asyncio
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core import gateway
from app.core.budget import BudgetExceeded
from app.core.config import BEDROCK_PRESETS, ModelRole
from app.runtime import checkpoint
from app.runtime.runs import RunRecord

from .check_fakes import CheckExample
from .check_helpers import lose_phone_reply, prepare
from .run_helpers import call
from .test_check_acceptance import serve
from .test_check_execution import SLOT, approve, enable_execution, start, submit_approval


def use_model_route(monkeypatch, model, route):
    monkeypatch.setenv("HEARTS_MAIN_MODEL", route)
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    monkeypatch.setattr(gateway, "build", Mock(return_value=model))


@pytest.mark.parametrize(
    ("route", "case", "outcome", "attempts"),
    [
        ("auto", "answered", "ANSWERED", 2),
        ("openai", "answered", "ANSWERED", 3),
        ("auto", "wrong_target", "UNKNOWN", 3),
        ("auto", "declined", "DECLINED", 3),
        ("auto", "recovered", "ANSWERED", 3),
        ("auto", "calendar", "CONFIRMED", 4),
    ],
)
def test_only_direct_verified_auto_inquiry_skips_final_judgment(
    monkeypatch, route, case, outcome, attempts
):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    assert isinstance(scene.raw, dict)
    report = scene.raw["inquiry_report"]
    assert isinstance(report, dict)
    if case == "wrong_target":
        # 도구는 answered를 반환해도 다른 예약에 대한 답변은 인정할 수 없다.
        report["target_match"] = "different"
    elif case == "declined":
        report.update(answer="declined", alternatives=[])
    execution = enable_execution(scene)
    if case == "recovered":
        send, recover = lose_phone_reply(monkeypatch, scene, TimeoutError)

    calendar = case == "calendar"
    option = "confirm_within_limits" if calendar else "inquire_only"
    followup = [[call("update_booking_calendar", "write", **SLOT)]] if calendar else []
    model = prepare(*followup, "모델이 작성한 최종 답변입니다.")
    use_model_route(monkeypatch, model, route)

    async def scenario():
        async with serve(
            monkeypatch, scene, model, storage, execution=execution, model_mode="openai"
        ) as (client, checks):
            run = await start(client, checks, scene)
            assert run.routes.automatic == (route == "auto")
            assert model.ainvoke.await_count == 2
            await approve(client, run, option)
            assert model.ainvoke.await_count == attempts
            url = f"/api/runs/{run.id}"
            view = (await client.get(url)).json()
            saved = (await checks.ledger.body(run.id))["closed_check"]
            booking = view["booking_result"]
            status = "completed" if outcome in ("ANSWERED", "CONFIRMED") else "failed"
            assert view["status"] == saved["status"] == status
            assert booking["outcome"] == saved["booking_result"]["outcome"] == outcome
            assert booking["calendar"] == ("updated" if calendar else "not_requested")
            assert view["message"] == booking["summary"] == saved["result"]["message"]
            if outcome == "ANSWERED":
                assert "문의" in view["message"] and "오전 11시" in view["message"]
                assert booking["alternatives"] == [SLOT["start"]]
                assert not saved.get("recheck") and not saved.get("missing")

        async with serve(
            monkeypatch, scene, model, storage, execution=execution, model_mode="openai"
        ) as (client, _):
            restored = (await client.get(url)).json()
            assert restored["status"] == status and restored["message"] == view["message"]
            assert restored["booking_result"] == booking
            assert model.ainvoke.await_count == attempts
            assert scene.phone.dial_count == 1
            assert scene.resources.update_calls == scene.resources.verify_calls == int(calendar)
            if case == "recovered":
                # 응답 유실 후에도 재발신하지 않고 같은 작업의 결과만 한 번 조회한다.
                send.assert_awaited_once()
                recover.assert_awaited_once_with(send.await_args.args[0])
                phone = saved["execution"]["phone"]
                assert phone["entered_at"] and phone["dispatch"] == "sent"

    asyncio.run(asyncio.wait_for(scenario(), 10))


def _assert_bound(record, now):
    routes = record["routes"]
    assert routes["main"] == BEDROCK_PRESETS["nova"]
    assert RunRecord.for_restore(record["run_id"], record, now).mode == "bedrock"
    for change in (
        {"mode": "mock"},
        {"routes": None},
        {"routes": routes | {"main_openai": True}},
        {"routes": routes | {"overrides": {"agent": "openai"}}},
        {"routes": routes | {"main": BEDROCK_PRESETS["ergo"]}, "bedrock_preset": "ergo"},
        {"usage_key_id": str(uuid4())},
        {"log_key_id": str(uuid4())},
    ):
        with pytest.raises(ValueError):
            RunRecord.for_restore(record["run_id"], record | change, now)


@pytest.mark.parametrize("failure", ["setup_timeout", "budget", "cancel"])
def test_model_failure_never_expands_the_saved_grant(monkeypatch, failure):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    model, execution = prepare(), enable_execution(scene)
    build = Mock(return_value=model)
    monkeypatch.setattr(gateway, "build", build)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.delenv("HEARTS_LLM_MODELS", raising=False)
    options = dict(execution=execution, model_mode="bedrock")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            run = await start(client, checks, scene)
            saved = await checks.ledger.body(run.id)
            if failure == "setup_timeout":
                _assert_bound(saved, scene.now())
            original = build.call_args
            assert original.args == (ModelRole.AGENT, run.routes)
            assert run.bedrock_preset == "nova"

        monkeypatch.setenv("HEARTS_MAIN_MODEL", "ergo")
        async with serve(monkeypatch, scene, model, storage, **options) as (client, checks):
            restored = checks.runs[run.id]
            url = f"/api/runs/{run.id}"
            if failure == "setup_timeout":
                # 승인 저장 후 모델 생성이 실패하면 발신하거나 다른 모델로 재시도하지 않는다.
                build.side_effect = TimeoutError
                await approve(client, restored)
            elif failure == "budget":
                model.ainvoke.side_effect = BudgetExceeded("exhausted")
                await approve(client, restored)
            else:
                entered = asyncio.Event()

                async def pending(*args, **kwargs):
                    entered.set()
                    await asyncio.Future()

                model.ainvoke.side_effect = pending
                await submit_approval(client, restored)
                await entered.wait()
                assert (await client.post(url + "/cancel")).status_code == 200

            view = (await client.get(url)).json()
            assert view["mode"] == "bedrock"
            assert build.call_args_list == [original, original]
            assert scene.resources.update_calls == 0
            if failure == "setup_timeout":
                assert view["status"] == "failed" and "booking_result" not in view
                assert model.ainvoke.await_count == 2
                scene.assert_read_only()
            else:
                assert scene.phone.dial_count == 1 and model.ainvoke.await_count == 3
                assert view["status"] == ("cancelled" if failure == "cancel" else "partial_failed")
                assert view["booking_result"]["outcome"] == "CONFIRMED"
                assert view["booking_result"]["calendar"] == "failed"

    asyncio.run(asyncio.wait_for(scenario(), 10))
