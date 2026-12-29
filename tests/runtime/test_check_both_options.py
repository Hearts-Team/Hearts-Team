"""문의와 확정을 모두 지원하면 모델이 무엇을 고르든 사용자가 두 선택을 함께 본다."""

import asyncio
from dataclasses import replace

import pytest

from app.runtime import checkpoint
from app.runtime.check_registry import ProposalRegistry
from mocks.check_fixtures import enable_execution

from .check_fakes import CheckExample
from .run_helpers import call, script
from .test_check_acceptance import body, inputs_for, path, serve
from .test_check_execution import SLOT, approve
from .test_check_models import use_model_route
from .test_proposal_checks import proposal

BOTH = ["inquire_only", "confirm_within_limits"]
READS = [call("inspect_booking", "target"), call("check_availability", "free")]


def registry_for(scene, **changes):
    # 원본 일정의 버전이 제안을 만든 버전과 같아야 서버가 직접 제안한다.
    source = scene.basis.source.model_copy(update={"revision": scene.target.event.revision})
    scene.basis = scene.basis.model_copy(update={"source": source})
    scene.proposals.add(scene.scope, scene.basis)
    registry = ProposalRegistry()
    registry.register(
        scene.scope, scene.basis.proposal.proposal_id, replace(inputs_for(scene), **changes)
    )
    return registry


async def check(client, checks, scene):
    assert (await client.post(path(scene), json=body())).status_code == 202
    (run,) = checks.runs.values()
    await run.worker
    scene.assert_read_only()
    (view,) = (await client.get("/api/pending")).json()
    return run, view


@pytest.mark.parametrize(
    "offer_both,confirm,options,calls",
    [(True, True, BOTH, 3), (True, False, BOTH[:1], 2), (False, True, BOTH[:1], 2)],
    ids=["both", "confirm-unsupported", "model-decides"],
)
def test_model_cannot_hide_the_confirm_option(monkeypatch, offer_both, confirm, options, calls):
    scene = CheckExample()
    if not confirm:
        support = scene.phone._fixtures[scene.confirm.requirements][1]
        scene.phone.register(scene.confirm, support.model_copy(update={"status": "unsupported"}))
    model = script(READS, [proposal("inquire_only")], [proposal()], "확인했습니다.")

    async def scenario():
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            registry=registry_for(scene, offer_both=offer_both),
        ) as (client, checks):
            _, view = await check(client, checks, scene)
            assert view["allowed_options"] == options
            assert model.ainvoke.await_count == calls

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("route", ["auto", "openai"])
def test_server_offers_both_without_asking_the_model(monkeypatch, route):
    scene = CheckExample()
    model = script([call("update_booking_calendar", "write", **SLOT)], "완료")
    use_model_route(monkeypatch, model, route)
    registry = registry_for(scene, offer_both=True, inquiry_target=lambda ctx: scene.target.refs)

    async def scenario():
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            registry=registry,
            execution=enable_execution(scene),
            model_mode="openai",
        ) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            (view,) = (await client.get("/api/pending")).json()
            assert view["allowed_options"] == BOTH
            assert len(view["approval"]["allowed_windows"]) == 2
            # 제안에는 모델을 부르지 않았고, 승인 전에는 전화도 쓰기도 없다.
            assert model.ainvoke.await_count == 0
            assert scene.phone.dial_count == scene.resources.update_calls == 0
            await approve(client, run)
            result = (await client.get(f"/api/runs/{run.id}")).json()
            assert result["booking_result"]["outcome"] == "CONFIRMED"
            assert result["booking_result"]["calendar"] == "updated"
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_changed_original_is_left_to_the_model(monkeypatch):
    scene = CheckExample()
    model = script([proposal()], "확인했습니다.")
    use_model_route(monkeypatch, model, "auto")
    # 등록부가 모르는 대상이면 서버가 대신 제안하지 않는다.
    other = scene.target.refs.model_copy(update={"contact_ref": "changed"})
    registry = registry_for(scene, offer_both=True, inquiry_target=lambda ctx: other)

    async def scenario():
        async with serve(
            monkeypatch,
            scene,
            model,
            checkpoint.memory_storage(),
            registry=registry,
            model_mode="openai",
        ) as (client, checks):
            _, view = await check(client, checks, scene)
            assert view["allowed_options"] == BOTH and model.ainvoke.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))
