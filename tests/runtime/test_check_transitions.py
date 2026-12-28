"""승인 직후의 단절과 원래 중단에 대한 폐기 응답을 가상 자료로 재현한다."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError
from langchain_core.messages import ToolMessage

from app.contracts.operations import ResourceReadError
from app.contracts.proactivity import StaleProblem
from app.core import gateway, throttling, usage
from app.core.bedrock_limiter import shared_limiter
from app.runtime import check_requests, checkpoint, router, runs
from app.runtime import checks as check_limits

from .check_fakes import CheckExample
from .run_helpers import call, script, until
from .test_check_acceptance import body, inputs_for, path, serve
from .test_check_execution import SLOT, enable_execution, start, submit_approval
from .test_check_execution import prepare as execution_model
from .test_check_pending import prepare
from .test_proposal_checks import limits_for, proposal
from .test_proposal_source import engine as engine
from .test_proposal_source import stored


def approve(run):
    return {
        "approval_id": str(run.approval.approval_id),
        "approve": True,
        "option_id": "confirm_within_limits",
    }


def test_confirm_only_survives_inquiry_outage_and_delayed_decision_ack(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = execution_model([call("update_booking_calendar", "write", **SLOT)], "완료")
    assess = scene.phone.assess
    inquiries = 0

    async def unavailable_inquiry(owner, requirements):
        nonlocal inquiries
        if requirements.mode == "inquire_only":
            inquiries += 1
            raise ResourceReadError("unavailable")
        return await assess(owner, requirements)

    monkeypatch.setattr(scene.phone, "assess", unavailable_inquiry)

    async def scenario():
        async with serve(
            monkeypatch, scene, model, storage, source=stored(engine, scene), execution=execution
        ) as (client, checks):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            (view,) = (await client.get("/api/pending")).json()
            assert view["allowed_options"] == ["confirm_within_limits"]
            assert (await client.get(address)).json()["booking_state"]["current"] == view
            payload = approve(run)
            other = payload | {"option_id": "inquire_only"}
            assert (await client.post(address + "/decision", json=other)).status_code == 422

            deadline = run.approval.expires_at
            scene.clock = decided_at = deadline - timedelta(seconds=1)
            commit = checks.ledger.commit_check_transition

            async def delayed_ack(*args):
                result = await commit(*args)
                scene.clock += timedelta(seconds=2)
                return result

            monkeypatch.setattr(checks.ledger, "commit_check_transition", delayed_ack)
            assert (await client.post(address + "/decision", json=payload)).status_code == 200
            await run.worker
            result = run.closed_check.execution
            assert result.decision.decided_at == decided_at
            assert deadline < result.phone.entered_at < scene.dial_before
            assert inquiries == 1
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert run.closed_check.status == "completed"

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("outcome", ["approved", "rejected", "absent", "cancel", "expired"])
def test_reconcile_without_restart_or_second_click(monkeypatch, outcome):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    monkeypatch.setattr(check_requests, "RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            url = address + "/decision"
            request = approve(run)
            reject = {"approval_id": request["approval_id"], "approve": False}
            if outcome == "rejected":
                request = reject
            ledger = checks.ledger
            read, commit = ledger.body, ledger.commit_check_transition
            offline = False
            writes, resumed = [], []

            async def lost(*args):
                nonlocal offline
                writes.append(run.id)
                if outcome != "absent":
                    await commit(*args)
                offline = True
                raise TimeoutError

            async def unavailable(key):
                if offline:
                    raise TimeoutError
                return await read(key)

            async def gate():
                resumed.append(run.check.grant.phone.operation_id)

            monkeypatch.setattr(ledger, "commit_check_transition", lost)
            monkeypatch.setattr(ledger, "body", unavailable)
            monkeypatch.setattr(run, "_approved_checkpoint", gate)
            assert (await client.post(url, json=request)).status_code == 503
            assert not runs.run_capacity().full and not resumed
            assert (await client.get(address)).status_code == 503
            assert (await client.get("/api/pending")).status_code == 503
            assert (await client.post(url, json=reject)).status_code == 503
            if outcome == "approved":
                scene.clock = run.approval.expires_at
                await run.close_wait("expired")  # 저장 결과가 도착하기 전에 타이머가 울렸다.
            if outcome == "cancel":
                monkeypatch.setattr(runs, "END_RETRY_SECONDS", 0.01)
                assert (await client.post(address + "/cancel")).status_code == 503
            if outcome == "expired":
                scene.clock = scene.dial_before
                # 기한만으로는 아직 결정을 저장했는지 알 수 없다.
                checks.registry.collect()
                assert (
                    checks.providers.inputs(scene.scope, run.check.proposal_id).phone is scene.phone
                )
            offline = False
            await until(lambda: run._submission is None)
            if outcome == "approved":
                await until(lambda: bool(resumed))
                assert resumed == [run.approval.action.operation_id]
            elif outcome in ("cancel", "expired"):
                await until(lambda: run.result is not None)
            saved = await read(run.id)
            detail = (await client.get(address)).json()["booking_state"]
            if outcome == "absent":
                assert detail["latest_decision"] is None and detail["current"]
                assert saved["waiting"] and saved["approval"]["status"] == "pending"
            else:
                latest = detail["latest_decision"]
                assert detail["current"] is None and latest["approve"] == request["approve"]
                assert latest["option_id"] == request.get("option_id")
                if outcome != "approved":
                    assert set(saved) == {"closed_check"}
                if outcome == "expired":
                    assert saved["closed_check"]["reason"] == "expired"
                    assert saved["closed_check"]["status"] == "cancelled"
            assert writes == [run.id] and len(resumed) == int(outcome == "approved")
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_replacement_after_discard_resumes_same_call_once(monkeypatch, engine):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    source, limits = stored(engine, scene), limits_for(scene)
    model = script(
        [call("inspect_booking", "read"), call("check_availability", "free")],
        [proposal()],
        [call("inspect_booking", "read2"), call("check_availability", "free2")],
        [call("propose_booking", "replacement", option="inquire_only")],
    )

    def server():
        return serve(monkeypatch, scene, model, storage, source=source, limits=limits)

    async def scenario():
        async with server() as (client, checks):
            await client.post(path(scene), json=body())
            (run,) = checks.runs.values()
            await run.worker
            url = f"/api/runs/{run.id}/decision"
            old = approve(run)
            scene.permissions = ()
            stopped = asyncio.Event()

            async def before_graph(*args):
                stopped.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(checks, "tools_for", before_graph)
            assert (await client.post(url, json=old)).status_code == 409
            await stopped.wait()
            row = await checks.ledger.body(run.id)
            assert row["approval"] is row["check"]["approval_notice"] is None
            assert not row["waiting"] and not row["check"].get("grant")
            (discard,) = row["check"]["discards"]
            assert discard["approval_id"] == old["approval_id"] and not discard["responded"]
            assert (await client.get("/api/pending")).json() == []

        # 그래프에 미실행 응답은 저장됐지만 모델이 새 제안을 만들기 전에 다시 중단한다.
        with monkeypatch.context() as patch:
            patch.setattr(model, "ainvoke", before_graph)
            stopped.clear()
            async with server() as (client, checks):
                await stopped.wait()
                assert (await client.get("/api/pending")).json() == []

        async with server() as (client, checks):
            current = checks.runs[run.id]
            await current.worker
            (replacement,) = (await client.get("/api/pending")).json()
            assert replacement["reason"] == "changed"
            assert replacement["allowed_options"] == ["inquire_only"]
            assert replacement["approval"]["approval_id"] != old["approval_id"]
            assert replacement["view_version"] == 4
            # 늦게 도착한 옛 승인 이벤트가 새 대기 화면에서 다시 노출돼서는 안 된다.
            current.events.insert(0, current._event("approval", approval_id=old["approval_id"]))
            stream = current.stream(0, booking_v2=True)
            async for event in stream:
                if "event: approval" in event:
                    assert replacement["approval"]["approval_id"] in event
                    break
            await stream.aclose()
            assert (await client.post(url, json=old)).status_code == 409
            assert current.check.discards[0].responded
            assert current.check.grant is current.check.decision is None
            messages = model.ainvoke.await_args_list[-1].args[0]
            (response,) = [
                m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "proposal"
            ]
            assert "실행하지 않았습니다" in response.content
        async with server() as (client, checks):
            assert (await client.get("/api/pending")).json() == [replacement]
            new = {
                "approval_id": replacement["approval"]["approval_id"],
                "approve": True,
                "option_id": "inquire_only",
            }
            result = await client.post(url, json=new)
            assert result.status_code == 200
            assert result.json()["booking_state"]["latest_decision"] == new
            assert model.ainvoke.await_count == 4
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_hold_timeout_releases_slot_and_only_rechecks_original_proposal(monkeypatch):
    monkeypatch.setattr(check_requests, "RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(check_requests, "MAX_PENDING_HOLDS", 1)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario(stage, patch):
        scene, storage, model = CheckExample(), checkpoint.memory_storage(), prepare()
        original = scene.proposals.hold
        started, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            started.set()
            if stage == "lost":
                await original(*args)
                raise TimeoutError
            try:
                await release.wait()
            except asyncio.CancelledError:
                if stage != "expire":
                    raise
                stopped.set()
                await release.wait()
            return await original(*args)

        hold = AsyncMock(side_effect=delayed)
        patch.setattr(scene.proposals, "hold", hold)
        other = CheckExample("checkup", scope=scene.scope)
        async with serve(patch, scene, model, storage, other_scene=other) as (client, checks):
            if stage == "lost":
                # 보류는 적용됐지만 전송 응답과 첫 저장 기한 조회 응답을 모두 잃는다.
                expires_at = checks.ledger.expires_at

                async def unavailable_once(key):
                    assert not runs.run_capacity().full and not model.ainvoke.await_count
                    if expiry.await_count == 1:
                        raise TimeoutError
                    return await expires_at(key)

                expiry = AsyncMock(side_effect=unavailable_once)
                patch.setattr(checks.ledger, "expires_at", expiry)
            request = body()
            assert (await client.post(path(scene), json=request)).status_code == 202
            (run,) = checks.runs.values()
            await started.wait()
            if stage != "lost":
                await until(lambda: not runs.run_capacity().full)
                assert not run.worker.done() and not run.approval and not model.ainvoke.await_count
                saved = await checks.ledger.body(run.id)
                assert saved["check"]["hold_pending"] and not saved["waiting"]
                if stage == "expire":
                    duplicate = await client.post(path(scene), json=request)
                    assert duplicate.json() == {"run_id": str(run.id)}
                    assert (await client.post(path(other), json=body())).status_code == 503
                    scene.clock = run.check.check_until
                    await run.worker
                    await stopped.wait()
                    release.set()
                    await until(lambda: not checks._holds)
                    assert run.closed_check.reason == "expired" and not run.approval
                    assert not model.ainvoke.await_count and not checks.runs
                elif stage == "delayed":
                    release.set()
            if stage in ("lost", "delayed"):
                await run.worker
                assert run.approval and not run.check.hold_pending
                if stage == "lost":
                    assert expiry.await_count == 2
                assert model.ainvoke.await_count == 2
        if stage == "restart":
            async with serve(patch, scene, model, storage) as (_, checks):
                restored = checks.runs[run.id]
                await until(lambda: not runs.run_capacity().full)
                assert not restored.approval and not model.ainvoke.await_count
                # 이전 요청의 적용 결과만 늦게 확인된다.
                scene.proposals.add(
                    scene.scope, scene.basis.model_copy(update={"hold_state": "accepted"})
                )
                await restored.worker
                assert restored.approval and not restored.check.hold_pending
        hold.assert_awaited_once()
        scene.assert_read_only()

    for stage in ("delayed", "lost", "expire", "restart"):
        with monkeypatch.context() as patch:
            asyncio.run(asyncio.wait_for(scenario(stage, patch), 5))


def test_check_deadline_blocks_model_after_saving_preparing_retrying_or_reserving(monkeypatch):
    async def scenario(stage, patch):
        scene, storage, model = CheckExample(), checkpoint.memory_storage(), prepare()
        deadline = scene.now() + timedelta(seconds=10)
        scene.proposals.add(
            scene.scope, scene.basis.model_copy(update={"history_complete_until": deadline})
        )

        async def expire(*args, **kwargs):
            scene.clock = deadline
            return reservation

        reservation, settle = object(), AsyncMock(return_value=[])
        if stage == "quota":
            # 모의 모델도 SDK와 같은 전송 경계를 지난다. 예약 후 만료되면 요청·과금은 없다.
            async def limited(messages):
                usage.active_usage.get().quotas = SimpleNamespace(reserve=expire, settle=settle)
                stub = SimpleNamespace(region_name="mock", model_id="mock")
                async with usage.transmission(stub, messages, {}):
                    pytest.fail("확인 기한이 지난 요청을 전송했습니다.")

            model.ainvoke.side_effect = limited
        elif stage == "retry":
            invoke = gateway.invoke

            async def retry(**kwargs):
                kwargs["delays"] = (0.01,)
                return await invoke(**kwargs)

            patch.setattr(gateway, "invoke", retry)
            patch.setattr(throttling, "sleep", expire)
            model.ainvoke.side_effect = ClientError(
                {"Error": {"Code": "ThrottlingException"}}, "Converse"
            )
        elif stage == "prepare":

            async def late_model(run):
                scene.clock = deadline
                return model

            patch.setattr(runs.Run, "_model", late_model)

        async with serve(patch, scene, model, storage) as (client, checks):
            if stage == "save":
                save = checks.ledger.save

                async def delayed(key, record, version):
                    await save(key, record, version)
                    if record.get("check", {}).get("selection", {}).get("binding"):
                        scene.clock = deadline

                patch.setattr(checks.ledger, "save", delayed)
            assert (await client.post(path(scene), json=body())).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            assert run.closed_check.reason == "expired"
            assert not run.approval and (await client.get("/api/pending")).json() == []
            assert model.ainvoke.await_count == int(stage in ("retry", "quota"))
            if stage == "quota":
                settle.assert_awaited_once_with(reservation, 0, usage=None)
                assert not shared_limiter()._active and not shared_limiter()._pending
            scene.assert_read_only()

    for stage in ("save", "prepare", "retry", "quota"):
        with monkeypatch.context() as patch:
            asyncio.run(asyncio.wait_for(scenario(stage, patch), 5))


def test_registration_after_restart_resumes_only_the_saved_step(monkeypatch):
    monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def scenario(approved, expire):
        scene, storage, request = CheckExample(), checkpoint.memory_storage(), body()
        execution = enable_execution(scene)
        model = execution_model("문의했어요.")
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            if approved:
                run = await start(client, checks, scene)
                original = run.approval
                monkeypatch.setattr(run, "_approved_checkpoint", AsyncMock())
                await submit_approval(client, run, "inquire_only")
                await run.worker
                deadline = original.expires_at
            else:
                interrupted = asyncio.Event()

                async def pause(messages):
                    interrupted.set()
                    await asyncio.Event().wait()

                with monkeypatch.context() as patch:
                    patch.setattr(model.ainvoke, "side_effect", pause)
                    assert (await client.post(path(scene), json=request)).status_code == 202
                    await interrupted.wait()
                (run,) = checks.runs.values()
                deadline = run.check.check_until
            saved = await checks.ledger.body(run.id)

        registry = check_requests.ProposalRegistry()
        async with serve(
            monkeypatch, scene, model, storage, registry=registry, execution=execution
        ) as (client, checks):
            restored = checks.runs[run.id]
            await until(lambda: not runs.run_capacity().full)
            assert not restored.worker.done() and not restored.booking_view
            # 정상 중단 표식의 저장·소진은 버전을 올리지만 기존 결정과 실행 키는 유지한다.
            current = (await checks.ledger.body(run.id))["check"]
            assert current.get("decision") == saved["check"].get("decision")
            assert current["basis_digest"] == saved["check"]["basis_digest"]
            if expire:
                scene.clock = deadline
            else:
                registry.register(scene.scope, scene.basis.proposal.proposal_id, inputs_for(scene))
            await restored.worker
            assert not scene.phone.dial_count and not scene.resources.update_calls
            if expire:
                assert restored.closed_check.reason == "expired"
                assert (await client.get("/api/pending")).json() == []
                return
            (view,) = (await client.get("/api/pending")).json()
            assert view["approval"]["run_id"] == str(run.id)
            if approved:
                assert view["reason"] == "reconfirm" and view["allowed_options"] == ["inquire_only"]
                assert restored.approval.action == original.action
                assert restored.approval.approval_id != original.approval_id
                assert restored.approval.expires_at == deadline and model.ainvoke.await_count == 2
            else:
                assert view["reason"] == "initial"
                retry = await client.post(path(scene), json=request)
                assert retry.json() == {"run_id": str(run.id)}

    for approved in (False, True):
        for expire in (False, True):
            asyncio.run(asyncio.wait_for(scenario(approved, expire), 5))


def test_hung_reads_leave_the_same_approval_available_after_restart(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    monkeypatch.setattr(runs, "MAX_ACTIVE", 1)

    async def no_response(*args):
        await asyncio.Event().wait()

    async def scenario():
        request = body()
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            with monkeypatch.context() as patch:
                patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.02)
                patch.setattr(scene.proposals, "inspect", no_response)
                assert (await client.post(path(scene), json=request)).status_code == 503
                assert not checks.runs and not checks.pending_count
            assert (await client.post(path(scene), json=request)).status_code == 202
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            (view,) = (await client.get("/api/pending")).json()
            before = await checks.ledger.body(run.id)
            with monkeypatch.context() as patch:
                patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.02)
                patch.setattr(scene.resources, "inspect_target", no_response)
                response = await client.post(address + "/decision", json=approve(run))
                assert response.status_code == 503 and not runs.run_capacity().full
                assert run._submission is None and await checks.ledger.body(run.id) == before

            # 취소 정리가 느리고 마지막에 조건 변경 예외를 보내도 기존 승인은 유지한다.
            cancelled, release, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def late_stale(*args):
                try:
                    await no_response()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                    ended.set()
                    raise StaleProblem from None

            with monkeypatch.context() as patch:
                patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.02)
                patch.setattr(scene.resources, "inspect_target", late_stale)
                attempt = asyncio.create_task(client.post(address + "/decision", json=approve(run)))
                try:
                    await cancelled.wait()
                    assert (await asyncio.wait_for(attempt, 1)).status_code == 503
                    assert not runs.run_capacity().full and run._submission is None
                finally:
                    release.set()
                await ended.wait()
            assert (await client.get("/api/pending")).json() == [view]
            assert await checks.ledger.body(run.id) == before and model.ainvoke.await_count == 2

        # 복원과 조회에서는 검증 전 대기를 숨기되 같은 승인 ID와 기한을 보존한다.
        inspect = scene.resources.inspect_target

        async def late_target(*args, **kwargs):
            try:
                await no_response()
            except asyncio.CancelledError:
                # 취소와 동시에 도착한 정상 응답도 이번 조회의 근거로 쓰지 않는다.
                return await inspect(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(check_limits, "READ_TIMEOUT_SECONDS", 0.02)
            patch.setattr(scene.resources, "inspect_target", late_target)
            async with serve(monkeypatch, scene, model, storage) as (client, checks):
                assert checks.runs[run.id]._checking_wait
                assert (await client.get(address)).status_code == 503
                assert (await client.get("/api/pending")).status_code == 503
                patch.undo()
                assert (await client.get("/api/pending")).json() == [view]
                assert (await client.get(address)).json()["booking_state"]["current"] == view
                assert not runs.run_capacity().full and model.ainvoke.await_count == 2
                scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize(
    "change", ["resolved", "no_overlap", "expired", "hung_expired", "cancel", "revoked"]
)
def test_recheck_at_click_and_again_under_lock(monkeypatch, engine, change):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    source = stored(engine, scene)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, source=source) as (client, checks):
            await client.post(path(scene), json=body())
            (run,) = checks.runs.values()
            await run.worker
            address = f"/api/runs/{run.id}"
            url, payload = address + "/decision", approve(run)
            before = await checks.ledger.body(run.id)
            scene.proposals.unavailable = True
            assert (await client.post(url, json=payload)).status_code == 503
            assert await checks.ledger.body(run.id) == before
            scene.proposals.unavailable = False
            if change == "resolved":
                assert source.store.resolve_proposal(scene.scope, scene.basis.proposal.proposal_id)
            elif change == "no_overlap":
                conflict = scene.basis.conflict
                del scene.resources.events[conflict.account_id, conflict.event_id]
            elif change == "revoked":
                scene.resources.revoked.add(scene.account.account_id)
            elif change == "expired":
                commit = checks.ledger.commit_check_transition

                async def cross_deadline(*args):
                    scene.clock = run.approval.expires_at
                    return await commit(*args)

                monkeypatch.setattr(checks.ledger, "commit_check_transition", cross_deadline)
            else:
                reading = asyncio.Event()

                async def pause_check(*args):
                    reading.set()
                    await asyncio.Event().wait()

                monkeypatch.setattr(checks, "verify_candidate", pause_check)
                monkeypatch.setattr(runs, "MAX_ACTIVE", 1)
                attempt = asyncio.create_task(client.post(url, json=payload))
                await reading.wait()
                assert not run._save_lock.locked() and runs.run_capacity().full
                if change == "hung_expired":
                    scene.clock = run.approval.expires_at
                    await run.close_wait("expired", run.approval.approval_id)
                else:
                    assert (await client.post(address + "/cancel")).status_code == 200
            if change in ("cancel", "hung_expired"):
                response = await attempt
                assert run._submission is None and not runs.run_capacity().full
            else:
                response = await client.post(url, json=payload)
            assert response.status_code == 409
            closed = (await checks.ledger.body(run.id))["closed_check"]
            assert not closed.get("decision") and "grant" not in closed
            if change in ("resolved", "no_overlap"):
                assert closed["discards"][0]["reason"] == "resolved"
                assert closed["status"] == "completed" and closed["resolve"]
                assert closed["booking_result"] is None
            elif change == "revoked":
                assert closed["discards"][0]["reason"] == "access_revoked"
                assert closed["status"] == "failed" and not closed["resolve"]
                assert "계정 연결과 권한" in (await client.get(address)).json()["message"]
            elif change in ("expired", "hung_expired"):
                assert closed["reason"] == "expired"
            assert (await client.get("/api/pending")).json() == []
            assert model.ainvoke.await_count == 2
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_late_read_error_cannot_hide_committed_decision(monkeypatch):
    scene, model, storage = CheckExample(), prepare(), checkpoint.memory_storage()
    monkeypatch.setattr(router, "MAX_RUNS", 1)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage) as (client, checks):
            await client.post(path(scene), json=body())
            (run,) = checks.runs.values()
            await run.worker
            url = f"/api/runs/{run.id}"
            reading, release = asyncio.Event(), asyncio.Event()
            verify = checks.verify_candidate

            async def pause_first(*args, **kwargs):
                if not reading.is_set():
                    reading.set()
                    await release.wait()
                    raise ResourceReadError("unavailable")
                await verify(*args, **kwargs)

            monkeypatch.setattr(checks, "verify_candidate", pause_first)
            old = asyncio.create_task(client.get(url))
            await reading.wait()
            reply = await client.post(url + "/decision", json=approve(run))
            assert reply.status_code == 200
            release.set()
            assert (await old).status_code == 503
            assert (await client.get(url)).json()["booking_state"] == reply.json()["booking_state"]
            assert (await client.get("/api/pending")).json() == []
            # 보관 기한이 지난 결정은 다음 접수의 목록 한도를 점유하지 않는다.
            scene.clock += timedelta(hours=2)
            other = await client.post("/api/runs", json={"message": "1 + 1", "mode": "mock"})
            assert other.status_code == 202
            assert (await client.get(url)).status_code == 404
            scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))
