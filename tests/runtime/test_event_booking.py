"""예약 승인 직후 중단한 실행은 알림을 재전송하지 않고 다음 SSE 번호부터 이어 간다."""

import asyncio
import json

from app.runtime import check_execution, checkpoint, runs
from app.runtime.router import events

from .check_fakes import CheckExample, Pause
from .check_helpers import prepare
from .run_helpers import call
from .test_check_acceptance import serve
from .test_check_execution import SLOT, enable_execution, start, submit_approval


def test_approved_booking_restores_events_after_unsaved_approval_notice(monkeypatch):
    scene, storage = CheckExample(), checkpoint.memory_storage()
    model = prepare([call("update_booking_calendar", "write", **SLOT)], "마쳤습니다.")
    execution = enable_execution(scene)
    pause = Pause()
    verify = check_execution.verify_calendar

    async def hold_before_update(*args, **kwargs):
        result = await verify(*args, **kwargs)
        await pause()
        return result

    monkeypatch.setattr(check_execution, "verify_calendar", hold_before_update)

    async def scenario():
        async with serve(monkeypatch, scene, model, storage, execution=execution) as (
            client,
            checks,
        ):
            run = await start(client, checks, scene)
            before = list(run.events)
            assert before.pop().startswith("event: approval\n")
            notice_id = len(before) + 1
            await submit_approval(client, run)
            async with pause:
                row = await checks.ledger.body(run.id)
                assert len(row["events"]) == len(before)
                assert row["last_sse_id"] == notice_id
                reader = checks.reader
                snapshot = await reader.graph.aget_state(reader._thread(run.id))
                progress = snapshot.values["progress"]
                assert progress["trace"]["sequence"] > row["trace"]["sequence"]
                count = len(progress["events"])
                following = run.events[notice_id : notice_id + count]
                assert len(following) == count > 0
                assert all(frame.startswith("data: ") for frame in following)
                calls = model.ainvoke.await_count

                # 예전 실행 행에는 승인 알림이 없지만 그래프의 시작 위치는 그 뒤였다.
                old_row = row | {"events": before}
                old_row.pop("last_sse_id")
                old_progress = progress | {"event_offset": notice_id, "events": following}
                old_progress.pop("last_sse_id", None)
                for record, update in ((old_row, old_progress), (row, progress)):
                    restored = runs.Run.from_record(
                        runs.RunRecord.model_validate(record), None, storage
                    )
                    restored.trace.restore_progress(update)
                    assert restored.trace.sequence == progress["trace"]["sequence"]
                    assert not any("event: approval" in frame for frame in restored.events)
                    for last_id in (notice_id - 1, notice_id):
                        stream = (await events(restored, last_id, v2=True)).body_iterator
                        for index, expected in enumerate(following, notice_id + 1):
                            head, data = (await anext(stream)).split("data: ", 1)
                            assert head == f"id: {index}\n"
                            assert json.loads(data) == json.loads(expected[6:])
                        await stream.aclose()
                assert model.ainvoke.await_count == calls
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            await run.worker

    asyncio.run(asyncio.wait_for(scenario(), 10))
