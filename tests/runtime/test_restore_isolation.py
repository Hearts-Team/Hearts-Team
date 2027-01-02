"""손상된 실행 한 건이 다른 실행의 복원·정리나 기동 상태를 바꾸지 않는다."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.contracts import ApprovalStatus
from app.runtime import runs

from .run_helpers import Bank, call, script, start, use


@pytest.mark.runtime_db
def test_bad_records_preserve_original_and_do_not_block_recovery(
    reopen, monkeypatch, caplog, run_logs
):
    private = "synthetic-private-input"
    bank = Bank()
    model = script([call(amount=3)], "실행 재개", "거절 확인")
    use(monkeypatch, model, bank.spec())

    async def scenario():
        async with reopen() as storage:
            # 읽지 못하는 행 뒤에 실제 승인 대기 기록과 정리할 종료 표시를 둔다.
            invalid = [str(uuid4()), str(uuid4())]
            await storage.store.aput(runs.RUNS, invalid[0], {"goal": private})
            await storage.store.aput(runs.RUNS, invalid[1], {"terminal": private})
            await storage.store.aput(runs.RUNS, private, {"terminal": "cancelled"})
            pending = start(storage)
            await pending.worker
            await pending.suspend()
            key = str(pending.id)
            original = (await storage.store.aget(runs.RUNS, key)).value
            marker = str(uuid4())
            await storage.store.aput(runs.RUNS, marker, {"terminal": "completed"})
            for changes in (
                {"mode": "previous-model"},
                {"run_id": key},  # 다른 행의 실행을 덮어쓰면 안 된다.
                {"waiting": True, "approval": None},
                {"waiting": False},  # 승인 대기를 건너뛰지 않는다.
                {"trace": {"started_at": private}},
                {
                    "waiting": False,
                    "approval": None,
                    "trace": original["trace"] | {"sequence": private},
                },
                {"trace": original["trace"] | {"bedrock": {"models": [None]}}},
                {"terminal": "cancelled"},  # 종료 표시와 실행 기록이 섞인 행
            ):
                other = str(uuid4())
                invalid.append(other)
                # 타 실행 이벤트 검사와 별개로 각 손상 조건 자체를 검증한다.
                events = [
                    event | {"data": event["data"] | {"run_id": other}}
                    for event in (
                        e.model_dump(mode="json") for e in runs.read_events(original["events"])
                    )
                ]
                value = original | {"run_id": other, "events": events} | changes
                await storage.store.aput(runs.RUNS, other, value)
            before = [await storage.store.aget(runs.RUNS, k) for k in [*invalid, private]]
            paused = start(storage)
            await paused.suspend()

        async with reopen() as storage:
            recovered = await runs.restore_runs(storage, None)
            assert set(recovered) == {pending.id, paused.id}
            await recovered[paused.id].worker
            assert recovered[paused.id].result.message == "실행 재개"
            assert await storage.store.aget(runs.RUNS, marker) is None
            for old in before:
                saved = await storage.store.aget(runs.RUNS, old.key)
                assert saved.value == old.value and saved.updated_at == old.updated_at
                await storage.store.adelete(runs.RUNS, old.key)
            excluded = [e for e in run_logs() if e["stage"] == "checkpoint"]
            assert sorted(e["run_id"] for e in excluded) == sorted(invalid)
            assert all(e["status"] == "stopped" for e in excluded)
            assert private not in caplog.text
            run = recovered[pending.id]
            assert run.waiting and run.approval == pending.approval
            assert run.decide(ApprovalStatus.REJECTED)
            await run.worker
            assert run.result.message == "거절 확인"
            assert not bank.sent and model.ainvoke.await_count == 3

    asyncio.run(scenario())


def test_restore_store_outage_is_not_a_bad_record(monkeypatch):
    storage = runs.memory_storage()
    monkeypatch.setattr(type(storage.store), "asearch", AsyncMock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        asyncio.run(runs.restore_runs(storage, None))
