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
from .test_check_acceptance import serve
from .test_check_execution import approve, enable_execution, prepare, start, submit_approval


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
