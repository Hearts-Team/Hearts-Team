"""제안 확인의 승인 대기만 검증한다. 결정, 발신, 일정 쓰기, 푸시 인계는 하지 않는다."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, PropertyMock
from uuid import UUID

import pytest

from app.contracts import BookingApprovalView, BookingViewState
from app.contracts.operations import ResourceReadError
from app.core.config import APPROVAL_TTL
from app.runtime import checkpoint, router, runs

from .check_fakes import CheckExample
from .run_helpers import call, script, until
from .test_check_acceptance import body, path, serve
from .test_proposal_checks import limits_for, proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored

LEGACY = {router.BOOKING_HEADER: "1"}
OTHER = {"other": "1"}


def prepare():
    return script(
        [call("inspect_booking", "read"), call("check_availability", "free")], [proposal()]
    )


def test_publish_once_after_save_and_recheck(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    limits = limits_for(scene)
    monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.01)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, limits=limits) as (client, checks):
            saving, saved, rechecking, publish = (asyncio.Event() for _ in range(4))
            offline, unreadable, recovered = (asyncio.Event() for _ in range(3))
            save, verify = checks.ledger.save, checks.verify_candidate
            read = checks.ledger.body
            attempts = []

            async def uncertain(run_id):
                if offline.is_set() and not recovered.is_set():
                    unreadable.set()
                    raise TimeoutError
                return await read(run_id)

            async def delayed(run_id, record, version):
                if record.get("approval"):
                    saving.set()
                    await saved.wait()
                    await save(run_id, record, version)
                    offline.set()
                    raise TimeoutError
                await save(run_id, record, version)

            async def recheck(run, state, **kwargs):
                if saved.is_set():
                    rechecking.set()
                    await publish.wait()
                    if not run.waiting:
                        attempts.append(state.candidate.view.approval)
                        if len(attempts) == 1:
                            raise TimeoutError
                        if len(attempts) == 2:
                            raise ConnectionError
                await verify(run, state, **kwargs)

            monkeypatch.setattr(checks.ledger, "save", delayed)
            monkeypatch.setattr(checks.ledger, "body", uncertain)
            monkeypatch.setattr(checks, "verify_candidate", recheck)
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            address = f"/api/runs/{run.id}"
            for step, resume in ((saving, saved), (rechecking, publish)):
                await step.wait()
                before = (await client.get(address)).json()
                assert before["status"] == "running" and "booking_approval" not in before
                assert before["booking_state"]["view_version"] == 1
                assert before["booking_state"]["current"] is None
                assert (await client.get("/api/pending")).json() == []
                assert not any("event: approval" in event for event in run.events)
                if step is saving:
                    assert (await checks.ledger.body(run.id))["check"]["approval_notice"] is None
                resume.set()
                if step is saving:
                    # 저장 응답과 직후의 조회를 모두 잃으면 목록도 미확정이다.
                    await unreadable.wait()
                    assert run._slot is None and not run.waiting and not run.approval
                    assert (await client.get(address)).status_code == 503
                    assert (await client.get("/api/pending")).status_code == 503
                    recovered.set()
            await run.worker
            response = await client.get("/api/pending")
            assert response.headers[router.BOOKING_HEADER] == "2"
            (current,) = response.json()
            detail = await client.get(address)
            assert detail.headers[router.BOOKING_HEADER] == "2"
            view = detail.json()
            assert view["approval"] is None and view["clarification"] is None
            assert view["booking_approval"] == current["approval"]
            state = BookingViewState.model_validate(view["booking_state"])
            assert state.current == BookingApprovalView.model_validate(current)
            assert state.view_version == 2 and state.current.duration_minutes == 30
            assert state.current.allowed_options == ("inquire_only", "confirm_within_limits")
            public = state.current.approval
            assert attempts == [public] * 3
            assert public.expires_at == scene.now() + APPROVAL_TTL
            assert public.calendar_effect == "update" and public.allowed_windows == scene.windows
            assert public.approval_id == run.approval.approval_id
            aid = str(public.approval_id)
            record = await checks.ledger.body(run.id)
            notice = record["check"]["approval_notice"]
            assert notice == {
                "scope": scene.scope.model_dump(mode="json"),
                "push": {
                    "kind": "approval",
                    "reference_id": aid,
                    "expires_at": current["approval"]["expires_at"],
                },
                "status": "pending",
            }
            assert record["approval"]["action"]["arguments"] == {
                "candidate_id": record["check"]["candidate"]["operation_id"]
            }
            for hidden in (
                "candidate_id",
                "approval_notice",
                "target_refs",
                scene.target.destination,
            ):
                assert hidden not in detail.text and hidden not in response.text
            (index,) = [
                i for i, event in enumerate(run.events) if event.startswith("event: approval")
            ]
            stream = run.stream(index, booking_v2=True)
            event = await anext(stream)
            await stream.aclose()
            assert json.loads(event.split("data: ")[1]) == {
                "run_id": str(run.id),
                "approval_id": aid,
            }
            assert (await client.get("/api/pending", headers=OTHER)).json() == []
            assert (await client.get(address, headers=OTHER)).status_code == 404
            legacy = await client.get(address, headers=LEGACY)
            assert "표시" in legacy.json()["message"]
            assert router.BOOKING_HEADER not in legacy.headers
            assert "booking_approval" not in legacy.json() and "booking_state" not in legacy.json()
            assert (await client.get("/api/pending", headers=LEGACY)).json() == []

        scene.clock += timedelta(minutes=5)
        async with serve(monkeypatch, scene, model, storage, limits=limits) as (client, checks):
            assert (await client.get("/api/pending")).json() == [current]
            assert (await client.get(address)).json()["booking_state"] == view["booking_state"]
            restored = checks.runs[run.id]
            assert not any("event: approval" in event for event in restored.events)
            closing, release = asyncio.Event(), asyncio.Event()
            save = checks.ledger.save

            async def pause_close(*args):
                closing.set()
                await release.wait()
                await save(*args)

            monkeypatch.setattr(checks.ledger, "save", pause_close)
            cancel = asyncio.create_task(client.post(address + "/cancel"))
            await closing.wait()
            assert (await client.get(address)).status_code == 503
            assert (await client.get("/api/pending")).status_code == 503
            release.set()
            closed = (await cancel).json()
            assert closed["status"] == "cancelled"
            end = BookingViewState.model_validate(closed["booking_state"])
            assert end.current is None and end.view_version == 3
            assert state.compare_to(end, run_id=run.id) == "ignore"
            assert (await client.get("/api/pending")).json() == []
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    "change", ["resolved", "conflict", "permission", "expired", "revoked", "not_found"]
)
def test_recheck_closes_old_approval(monkeypatch, engine, change):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            if change == "resolved":
                scene.proposals.unavailable = True
                for url in (address, "/api/pending"):
                    assert (await client.get(url)).status_code == 503
                scene.proposals.unavailable = False
                (current,) = (await client.get("/api/pending")).json()
                assert current["approval"]["approval_id"] == str(run.approval.approval_id)
                assert source.store.resolve_proposal(scene.scope, scene.basis.proposal.proposal_id)
            elif change == "conflict":
                ref = scene.basis.conflict
                events = scene.resources.events
                k = ref.account_id, ref.event_id
                events[k] = events[k].model_copy(update={"revision": "new"})
            elif change == "permission":
                scene.permissions = ()
            elif change == "revoked":
                scene.resources.revoked.add(scene.account.account_id)
            elif change == "not_found":
                scene.proposals.inspect = AsyncMock(side_effect=ResourceReadError("not_found"))
            else:
                scene.clock = run.approval.expires_at
            assert (await client.get("/api/pending")).json() == []
            view = (await client.get(address)).json()
            reason, status = {
                "resolved": ("resolved", "completed"),
                "expired": ("expired", "cancelled"),
                "revoked": ("access_revoked", "failed"),
            }.get(change, ("stale", "cancelled"))
            assert view["status"] == status
            assert ("계정 연결과 권한" in view["message"]) == (change == "revoked")
            assert "booking_approval" not in view and "booking_result" not in view
            assert view["booking_state"]["current"] is None
            saved = await checks.ledger.body(run.id)
            assert set(saved) == {"closed_check"}
            closed = saved["closed_check"]
            assert closed["reason"] == reason
            assert closed["resolve"] == (change == "resolved")
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("cause", ["permission", "unsupported", "permission_timeout"])
def test_inquiry_only_and_missing_checkpoint(monkeypatch, cause):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    if cause == "permission":
        scene.permissions = ()
    else:
        # 확정용 권한을 못 읽어도 개인정보를 제공하지 않는 문의 근거는 독립적이다.
        permissions = PropertyMock(side_effect=TimeoutError("provider detail"))
        monkeypatch.setattr(CheckExample, "permissions", permissions, raising=False)
        if cause == "unsupported":
            _, support, _ = scene.phone._fixtures[scene.confirm.requirements]
            scene.phone.register(
                scene.confirm, support.model_copy(update={"status": "unsupported"})
            )
    model = script(
        [call("inspect_booking", "read"), call("check_availability", "free")],
        [proposal()],
        [call("propose_booking", "inquiry", option="inquire_only")],
    )

    async def scenario():
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            request = body()
            assert (await client.post(path(scene), json=request)).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            (only,) = (await client.get("/api/pending")).json()
            assert run.check.call_id == "inquiry"
            assert only["allowed_options"] == ["inquire_only"]
            assert only["confirm_before"] is only["calendar_before"] is None
            assert only["approval"]["calendar_effect"] == "none"
            assert not only["approval"]["disclosure_fields"]
            if cause == "unsupported":
                permissions.assert_not_called()
            elif cause == "permission_timeout":
                permissions.assert_called()
                assert "provider detail" not in str(model.ainvoke.await_args_list)
            assert (await client.get("/api/pending", headers=LEGACY)).json() == []
        await storage.saver.adelete_thread(str(run.id))
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            address = f"/api/runs/{run.id}"
            assert not checks.runs and model.ainvoke.await_count == 3
            for payload in (request, body()):
                assert (await client.post(path(scene), json=payload)).status_code == 503
            assert (await client.get(address)).status_code == 503
            assert (await client.get("/api/pending")).status_code == 503
            assert (await client.get(address, headers=OTHER)).status_code == 404
            assert (await client.get("/api/pending", headers=OTHER)).json() == []
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_unusable_inquiry_preserves_confirmation_timeout(monkeypatch):
    async def scenario():
        for invalid in ("expired", "missing_control", "expires_before_offer"):
            scene = CheckExample()
            assess = scene.phone.assess
            change = {
                "expired": {"valid_until": scene.now()},
                "missing_control": {"enforces": ()},
                "expires_before_offer": {"valid_until": scene.now() + timedelta(seconds=1)},
            }[invalid]

            async def read(scope, requirements):
                if requirements.mode == "confirm_within_limits":
                    raise TimeoutError
                return (await assess(scope, requirements)).model_copy(update=change)

            scene.phone.assess = read
            if invalid == "expires_before_offer":
                # 처음에는 문의가 가능했지만 빈 시간을 확인하는 사이 지원 기한이 지났다.
                events = scene.resources.list_events

                async def delayed(scope, period):
                    if period == scene.windows[0]:
                        scene.clock = change["valid_until"]
                    return await events(scope, period)

                scene.resources.list_events = delayed
            model = script(
                [call("inspect_booking", "read")],
                [call("check_availability", "free")],
                [proposal("inquire_only")],
                "예약을 바꿨어요.",
            )
            async with serve(monkeypatch, scene, model, checkpoint.memory_storage()) as (
                client,
                checks,
            ):
                response = await client.post(path(scene), json=body())
                assert response.status_code == 202
                run_id = UUID(response.json()["run_id"])
                await until(lambda: run_id not in checks.runs)
                closed = (await checks.ledger.body(run_id))["closed_check"]
                assert closed["status"] == "failed" and closed["reason"] == "source_unavailable"
                assert (await client.get("/api/pending")).json() == []
                scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_legacy_request_cannot_omit_duration_and_deadlines(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()

    async def scenario():
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            client.headers.pop(router.BOOKING_HEADER)
            response = await client.post(path(scene), json=body())
            address = "/api/runs/" + response.json()["run_id"]
            (run,) = checks.runs.values()
            await run.worker
            view = (await client.get(address)).json()
            assert view["status"] == "failed" and "표시" in view["message"]
            assert not run.approval and (await client.get("/api/pending")).json() == []
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_lost_graph_before_wait_commit_never_restarts_model(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()

    async def scenario():
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            blocked = asyncio.Event()
            save = checks.ledger.save

            async def lose_wait(run_id, record, version):
                if record.get("approval"):
                    blocked.set()
                    raise TimeoutError
                await save(run_id, record, version)

            monkeypatch.setattr(checks.ledger, "save", lose_wait)
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await blocked.wait()
            assert not run.waiting and not run.approval
            assert (await checks.ledger.body(run.id))["view_version"] == 1

        await storage.saver.adelete_thread(str(run.id))
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            assert not checks.runs and model.ainvoke.await_count == 2
            assert (await client.get(f"/api/runs/{run.id}")).status_code == 503
            assert (await client.get("/api/pending")).status_code == 503
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))
