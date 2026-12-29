"""격리된 CI DB에서 정상 종료 뒤 재복원 중인 프로세스를 실제로 중단한다."""

import asyncio
import os
import signal
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.contracts.booking import CallEvidence
from app.runtime import check_execution, checkpoint, runs

from .check_fakes import CheckExample, Pause
from .crash_server import server_context
from .run_helpers import DATABASE, call
from .test_check_acceptance import body, path, serve
from .test_check_execution import enable_execution, prepare

pytestmark = [
    pytest.mark.runtime_db,
    pytest.mark.skipif(not DATABASE, reason="격리된 PostgreSQL 필요"),
    pytest.mark.usefixtures("check_records"),
]


class _LiveExample(CheckExample):
    def now(self):
        return datetime.now(UTC)


def _providers(scene, journal):
    """프로세스별 카운터 대신 테스트 전용 파일에 동작 종류만 남긴다."""
    execution = enable_execution(scene, report=lambda _: None)
    report = scene.raw["report"]
    model = prepare(
        [call("update_booking_calendar", "write", start=report["start"], end=report["end"])],
        "마쳤어요.",
    )

    def track(provider, method):
        original = getattr(provider, method)

        async def recorded(*args, **kwargs):
            with journal.open("a") as log:
                print(method, file=log)
            result = await original(*args, **kwargs)
            if method == "invoke":
                action = args[0]
                scene.phone.publish(
                    action,
                    CallEvidence.model_validate(
                        report | {"operation_id": action.operation_id, "confirmed_at": scene.now()}
                    ),
                )
                return await scene.phone.recover(action)
            return result

        setattr(provider, method, recorded)

    track(model, "ainvoke")
    track(scene.phone, "invoke")
    track(execution.store, "try_claim")
    track(scene.resources, "update_guarded")
    return model, execution


async def _suspend(patch, scene, journal, storage, cut):
    model, execution = _providers(scene, journal)
    written = Pause()
    save = check_execution.save_execution

    async def stop_after_save(run, *args, **kwargs):
        result = await save(run, *args, **kwargs)
        state = run.check.execution
        if not kwargs.get("marker") and (
            (cut == "phone" and state.phone.observed_at)
            or (cut == "calendar" and state.calendar and not state.calendar.entered_at)
        ):
            await written()
        return result

    patch.setattr(check_execution, "save_execution", stop_after_save)
    async with serve(patch, scene, model, storage, execution=execution) as (client, checks):
        response = await client.post(path(scene), json=body())
        run_id = UUID(response.raise_for_status().json()["run_id"])
        run = checks.runs[run_id]
        await run.worker
        decision = {
            "approval_id": str(run.approval.approval_id),
            "approve": True,
            "option_id": "confirm_within_limits",
        }
        (await client.post(f"/api/runs/{run.id}/decision", json=decision)).raise_for_status()
        await asyncio.wait_for(written.reached.wait(), 10)
    assert run.check.execution.suspended_version == run.check.version
    return run_id, run.check


def _cancel_in_process(sender, scope, anchor, journal, run_id, env):
    # forkserver는 처음 켤 때의 환경을 물려주므로 지금 시험의 환경으로 바꾼다.
    os.environ.clear()
    os.environ.update(env)

    async def scenario():
        scene = _LiveExample(scope=scope, anchor=anchor)
        model, execution = _providers(scene, journal)
        for _ in range(runs.MAX_ACTIVE):
            runs.run_capacity().reserve()

        async def before_cancel(run, *args, **kwargs):
            assert run.id == run_id and run._cancellation
            sender.send(run.check.version)
            await asyncio.Future()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(runs, "save_execution", before_cancel)
            async with checkpoint.open_storage() as storage:
                assert isinstance(storage.store, checkpoint.RuntimeStore)
                async with serve(patch, scene, model, storage, execution=execution) as (
                    client,
                    checks,
                ):
                    assert checks.runs[run_id].check.execution.suspended_version is None
                    await client.post(f"/api/runs/{run_id}/cancel")
                    raise AssertionError("취소 저장 직전 중단에 도달하지 못했습니다.")

    asyncio.run(scenario())


@pytest.mark.parametrize("cut", ["phone", "calendar"])
def test_consumed_marker_cannot_authorize_after_process_death(monkeypatch, tmp_path, cut):
    monkeypatch.setenv("RUNTIME_DATABASE_URL", DATABASE)
    anchor = datetime.now(UTC) - timedelta(minutes=1)
    scene, journal = _LiveExample(anchor=anchor), tmp_path / "effects.txt"

    async def first():
        with monkeypatch.context() as patch:
            async with checkpoint.open_storage() as storage:
                assert isinstance(storage.store, checkpoint.RuntimeStore)
                return await _suspend(patch, scene, journal, storage, cut)

    run_id, before = asyncio.run(first())
    expected = ["ainvoke", "ainvoke", "invoke"] + (["ainvoke"] if cut == "calendar" else [])
    assert journal.read_text().splitlines() == expected
    ctx = server_context()
    receiver, sender = ctx.Pipe(duplex=False)
    process = ctx.Process(
        target=_cancel_in_process,
        args=(sender, scene.scope, anchor, journal, run_id, dict(os.environ)),
    )
    process.start()
    sender.close()
    try:
        assert receiver.poll(25) and receiver.recv() == before.version + 1
        process.kill()
        process.join(5)
        assert process.exitcode == -signal.SIGKILL
    finally:
        receiver.close()
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()

    async def last():
        restored = _LiveExample(scope=scene.scope, anchor=anchor)
        model, execution = _providers(restored, journal)
        async with checkpoint.open_storage() as storage:
            async with serve(monkeypatch, restored, model, storage, execution=execution) as (
                client,
                checks,
            ):
                response = await client.get(f"/api/runs/{run_id}")
                view = response.raise_for_status().json()
                assert (
                    view["status"] == "partial_failed"
                    and view["booking_result"]["outcome"] == "CONFIRMED"
                )
                record = (await checks.ledger.body(run_id))["closed_check"]
                saved = record["execution"]
                assert saved["phone"] == before.execution.phone.model_dump(mode="json")
                assert saved["calendar"] == before.execution.model_dump(mode="json")["calendar"]
                assert not saved["suspended_version"] and saved["blocked"] == "unclean_restart"
                assert record["decision"] == before.decision.model_dump(mode="json")

    asyncio.run(last())
    assert journal.read_text().splitlines() == expected
