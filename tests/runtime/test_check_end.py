"""종료 판정과 재시작 후 조회는 저장한 한 건의 결과만 사용한다."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import UUID

from app.contracts.operations import ResourceReadError
from app.runtime import checkpoint

from .check_fakes import CheckExample
from .run_helpers import call, script, until
from .test_check_acceptance import body, path, serve
from .test_check_execution import SLOT, approve, enable_execution, prepare, start


async def _check_view(client, address, closed):
    response = await client.get(address)
    assert response.status_code == 200
    view = response.json()
    assert view["result_version"] == closed["result_version"] == 1
    assert view["booking_result"] == closed["booking_result"]
    assert view["result_preview"] == closed["result_preview"]
    assert view["status"] == closed["result"]["status"]
    assert view["message"] == closed["result"]["message"] == view["booking_result"]["summary"]
    assert view["approval"] is None and view["booking_state"]["current"] is None
    decision = closed["decision"]["decision"]
    assert view["booking_state"]["latest_decision"] == decision
    assert (await client.post(address + "/decision", json=decision)).status_code == 409
    assert (await client.post(address + "/cancel")).json() == view
    # 이전 실행의 이벤트 번호는 종료 결과에 적용하지 않는다.
    events = await client.get(address + "/events", headers={"Last-Event-ID": "99999"})
    assert events.status_code == 200
    event, payload = events.text.strip().splitlines()
    assert event == "event: result" and json.loads(payload.removeprefix("data: ")) == view
    for endpoint in (address, address + "/events"):
        assert (await client.get(endpoint, headers={"other": "1"})).status_code == 404
    return view


def test_repair_missing_calendar_once_and_read_same_result_after_restart(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare(
        "이미 캘린더에 반영했습니다.",
        # 승인 밖인 오후 2시와 승인 안이지만 확정되지 않은 오전 10시를 따로 시도한다.
        [
            call(
                "update_booking_calendar",
                "outside",
                start="2030-04-12T14:00:00+09:00",
                end="2030-04-12T14:30:00+09:00",
            )
        ],
        [
            call(
                "update_booking_calendar",
                "wrong",
                start="2030-04-12T10:00:00+09:00",
                end="2030-04-12T10:30:00+09:00",
            )
        ],
        [call("update_booking_calendar", "repair", **SLOT)],
        "모델의 마지막 응답",
    )

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            address = f"/api/runs/{run.id}"
            await approve(client, run)
            closed = (await checks.ledger.body(run.id))["closed_check"]
            assert closed["execution"]["repair_entered"] and not closed["missing"]
            assert closed["execution"]["calendar"]["call_id"] == "repair"
            assert closed["status"] == "completed" and not closed["cleanup_pending"]
            assert closed["booking_result"]["outcome"] == "CONFIRMED"
            assert closed["booking_result"]["calendar"] == "updated"
            assert run.id not in checks.runs
            first = await _check_view(client, address, closed)
            assert "모델의 마지막 응답" not in first["message"]
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            assert run.id not in checks.runs
            assert first == await _check_view(client, address, closed)
            assert (await checks.ledger.body(run.id))["closed_check"] == closed
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            assert model.ainvoke.await_count == 7

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_lost_end_reply_and_failed_cleanup_only_retry_cleanup(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare("모두 마쳤어요.", "캘린더까지 바꿨어요.")
    activity = AsyncMock(wraps=storage.activities.record)
    monkeypatch.setattr(storage.activities, "record", activity)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            save = checks.ledger.save
            attempts = []

            async def lose_reply(run_id, record, expected_version):
                await save(run_id, record, expected_version)
                if "closed_check" in record:
                    attempts.append(record["closed_check"])
                    raise TimeoutError

            with monkeypatch.context() as patch:
                patch.setattr(checks.ledger, "save", lose_reply)
                failed = AsyncMock(side_effect=ConnectionError)
                patch.setattr(storage.saver, "adelete_thread", failed)
                await approve(client, run)
                failed.assert_awaited_once_with(str(run.id))
            closed = (await checks.ledger.body(run.id))["closed_check"]
            assert attempts == [closed] and closed["cleanup_pending"]
            assert closed["status"] == "partial_failed" and closed["missing"] == ["calendar"]
            assert closed["booking_result"]["calendar"] == "failed" and closed["resolve"]
            assert run.result.message == closed["booking_result"]["summary"]
            assert run.id not in checks.runs and "캘린더까지 바꿨어요" not in run.result.message
            assert closed["execution"]["repair_entered"] and model.ainvoke.await_count == 4
        cleanup = AsyncMock(wraps=storage.saver.adelete_thread)
        monkeypatch.setattr(storage.saver, "adelete_thread", cleanup)
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            cleanup.assert_awaited_once_with(str(run.id))
            saved = (await checks.ledger.body(run.id))["closed_check"]
            assert not saved["cleanup_pending"] and saved["expires_at"] == closed["expires_at"]
            assert saved["first_result_digest"] == closed["first_result_digest"]
            assert run.id not in checks.runs
            await _check_view(client, f"/api/runs/{run.id}", closed)
            activity.assert_awaited_once()
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            assert model.ainvoke.await_count == 4

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_check_only_requires_explicit_unsupported_and_resumes_end_only(monkeypatch):
    from app.runtime.runs import Run

    async def scenario():
        for inquiry, confirm, reason in (
            ("unsupported", "unsupported", "call_unsupported"),
            ("unsupported", "unavailable", "source_unavailable"),
            ("supported", "unsupported", "confirmation_unsupported"),
        ):
            complete = reason == "call_unsupported"
            scene, storage = CheckExample(), checkpoint.memory_storage()
            model = script([call("inspect_booking", "target")], "예약도 일정도 바꿨어요.")
            for call_request, status in ((scene.inquiry, inquiry), (scene.confirm, confirm)):
                _, support, _ = scene.phone._fixtures[call_request.requirements]
                scene.phone.register(call_request, support.model_copy(update={"status": status}))
            async with serve(monkeypatch, scene, model, storage) as (client, checks):
                with monkeypatch.context() as patch:
                    if complete:
                        # 그래프 종료와 종료 행 저장 사이에 중단한다.
                        patch.setattr(Run, "_finish", AsyncMock())
                    assert (await client.post(path(scene), json=body())).status_code == 202
                    (run,) = checks.runs.values()
                    await run.worker
                    if complete:
                        assert run.result is None
                calls = model.ainvoke.await_count
            async with serve(monkeypatch, scene, model, storage) as (client, checks):
                response = await client.get(f"/api/runs/{run.id}")
                assert response.status_code == 200
                view = response.json()
                closed = (await checks.ledger.body(run.id))["closed_check"]
                assert closed["reason"] == reason and not closed["resolve"]
                assert closed["missing"] == ([] if complete else ["check"])
                assert view["status"] == ("completed" if complete else "failed")
                assert ("직접 연락" in view["message"]) == (confirm == "unsupported")
                assert ("확인을 종료" in view["message"]) == (confirm == "unavailable")
                assert "booking_result" not in view and "바꿨어요" not in view["message"]
                assert model.ainvoke.await_count == calls
                assert run.id not in checks.runs
                scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_accepted_check_reports_only_the_last_verified_read_failure(monkeypatch):
    async def scenario():
        for reason, guidance in (
            ("access_revoked", "계정 연결과 권한"),
            ("source_unavailable", "직접 문의"),
            ("unverified", "처리 조건을 확인하지 못했습니다"),
        ):
            scene = CheckExample()
            resources = scene.resources
            inspect = resources.inspect_target
            reads = [[call("inspect_booking", "target")], [call("check_availability", "free")]]
            if reason == "access_revoked":
                # 접수는 끝났지만 아직 모델을 시작하기 전이다.
                resources.list_accounts = AsyncMock(side_effect=ResourceReadError("revoked"))
            else:
                failures = [TimeoutError("provider detail")]
                if reason == "unverified":
                    # 재조회에서 더는 지연 근거가 없다. 불충분한 응답으로 부재를 단정하지 않는다.
                    failures.append(ResourceReadError("incomplete"))
                    reads.append([call("inspect_booking", "retry")])
                resources.inspect_target = AsyncMock(side_effect=failures)
            model = script(*reads, "변경을 완료했습니다.")
            async with serve(monkeypatch, scene, model, checkpoint.memory_storage()) as (
                client,
                checks,
            ):
                request = body()
                if reason != "unverified":
                    # 같은 장애라도 접수 전에는 실행 결과나 사유를 공개하지 않는다.
                    revoked = reason == "access_revoked"
                    error = ResourceReadError("revoked" if revoked else "unavailable")
                    with monkeypatch.context() as patch:
                        patch.setattr(scene.proposals, "inspect", AsyncMock(side_effect=error))
                        before = await client.post(path(scene), json=request)
                        assert before.status_code == (404 if revoked else 503)
                        assert "run_id" not in before.json() and not checks.runs
                        model.ainvoke.assert_not_awaited()
                response = await client.post(path(scene), json=request)
                assert response.status_code == 202
                run_id = UUID(response.json()["run_id"])
                await until(lambda: run_id not in checks.runs)
                closed = (await checks.ledger.body(run_id))["closed_check"]
                assert closed["reason"] == reason and closed["missing"] == ["check"]
                view = (await client.get(f"/api/runs/{run_id}")).json()
                assert view["status"] == "failed" and "booking_result" not in view
                assert guidance in view["message"]
                assert view["message"] == view["result_preview"]["notice"]
                assert "완료했습니다" not in view["message"] and "provider detail" not in str(view)
                if reason == "source_unavailable":
                    assert "다시 확인" not in view["message"]
                    resources.inspect_target = AsyncMock(wraps=inspect)
                    repeat = await client.post(path(scene), json=body())
                    assert repeat.status_code == 202 and repeat.json() == response.json()
                    assert (await client.get(f"/api/runs/{run_id}")).json() == view
                    resources.inspect_target.assert_not_awaited()
                assert model.ainvoke.await_count == (
                    0 if reason == "access_revoked" else len(reads) + 1
                )
                scene.assert_read_only()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_finished_graph_recovers_verified_changes_without_reopening_providers(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    execution = enable_execution(scene)
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "모델 응답")

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            with monkeypatch.context() as patch:
                patch.setattr(run, "_finish", AsyncMock())
                await approve(client, run)
            assert run.check.execution.finished and not run.result
            calls = model.ainvoke.await_count
        # 승인·발신 모듈을 다시 만들지 않고 저장된 그래프와 최초 승인 근거만 대조한다.
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            view = (await client.get(f"/api/runs/{run.id}")).json()
            assert view["status"] == "completed" and view["booking_result"]["calendar"] == "updated"
            assert run.id not in checks.runs and model.ainvoke.await_count == calls
            assert scene.phone.dial_count == scene.resources.update_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 10))
