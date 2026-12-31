"""옛 SSE 기록을 복원해도 승인이나 모델을 다시 실행하지 않는다."""

import asyncio
import json
from copy import deepcopy
from uuid import uuid4

from app.runtime import runs

from .run_helpers import Bank, call, script, start, use


async def pending_record(storage):
    run = start(storage)
    await run.worker
    assert run.waiting and run.approval
    await run.suspend()
    row = (await storage.store.aget(runs.RUNS, str(run.id))).value
    assert all(isinstance(item, str) for item in row["events"])
    return run, row


def test_legacy_sse_survives_two_restores_and_stays_readable_on_rollback(monkeypatch):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, bank.spec())

    async def scenario():
        storage = runs.memory_storage()
        run, row = await pending_record(storage)
        key = str(run.id)
        # 옛 SSE에는 도구 결과가 빠져 있다. 성공을 추정해서 채우지 않는다.
        agent = {
            "run_id": key,
            "task_id": str(run.task.task_id),
            "sequence": 1,
            "event_type": "tool_completed",
            "occurred_at": "2025-01-01T00:00:00Z",
            "call_index": 1,
            "tool_name": "look",
        }
        search = {
            "run_id": key,
            "search": {
                "query": "가상 자료\n둘째 줄",
                "sources": [],
                "status": "searching",
                "acknowledgement": "찾아볼게요",
            },
        }
        approval = {"run_id": key, "approval_id": str(run.approval.approval_id)}
        legacy = [
            "data: " + json.dumps(agent),
            "event: search\ndata: " + json.dumps(search, ensure_ascii=False),
            "event: approval\ndata: " + json.dumps(approval),
        ]
        row.pop("last_sse_id")
        await storage.store.aput(runs.RUNS, key, row | {"events": legacy})
        before = await storage.store.aget(runs.RUNS, key)
        expected = deepcopy(before.value)
        restored = (await runs.restore_runs(storage, None))[run.id]
        after = await storage.store.aget(runs.RUNS, key)
        assert after.value == expected and after.updated_at == before.updated_at

        converted = [e.model_dump(mode="json") for e in restored._recovery_record().events]
        assert [e["seq"] for e in converted] == [1, 2, 3]
        assert [e["kind"] for e in converted] == ["agent", "search", "approval"]
        assert [e["data"] for e in converted] == [agent, search, approval]
        assert len({e["event_key"] for e in converted}) == 3
        await restored.suspend()
        stored = (await storage.store.aget(runs.RUNS, key)).value
        assert all(isinstance(frame, str) for frame in stored["events"])
        assert [e.model_dump(mode="json") for e in runs.read_events(stored["events"])] == converted
        again = (await runs.restore_runs(storage, None))[run.id]
        assert again.waiting and again.approval == run.approval
        assert list(again.events) == list(restored.events)
        assert len(again.events) == len(legacy)
        stream = again.stream(0)
        for index, frame in enumerate(legacy, 1):
            header, payload = frame.split("data: ", 1)
            actual, body = (await anext(stream)).split("data: ", 1)
            assert actual == f"id: {index}\n{header}"
            assert json.loads(body) == json.loads(payload)
        await stream.aclose()
        assert model.ainvoke.await_count == 1 and not bank.sent
        await again.cancel()

    asyncio.run(scenario())


def test_corrupt_events_are_isolated_without_rewriting_or_logging(monkeypatch, caplog, run_logs):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, bank.spec())
    private = "synthetic-private-approval"

    async def scenario():
        storage = runs.memory_storage()
        run, row = await pending_record(storage)
        row["events"] = [e.model_dump(mode="json") for e in runs.read_events(row["events"])]
        bad = {}
        for problem in (
            "null",
            "foreign",
            "foreign-task",
            "legacy-extra",
            "extra",
            "gap",
            "counter",
            "reverse",
            "boolean",
            "sse",
        ):
            key = str(uuid4())
            data = {"run_id": key, "approval_id": str(run.approval.approval_id)}
            event = {
                "seq": 1,
                "sse_id": 1,
                "kind": "approval",
                "event_key": f"approval:{data['approval_id']}",
                "data": data,
            }
            if problem == "null":
                event = "data: null"
            elif problem == "foreign":
                data["run_id"] = str(run.id)
            elif problem == "foreign-task":
                event = deepcopy(row["events"][0])
                assert event["kind"] == "agent"
                event["data"].update(run_id=key, task_id=str(uuid4()))
            elif problem == "gap":
                event["seq"] = 2
            else:
                data["body"] = private
                if problem == "legacy-extra":
                    event = "event: approval\ndata: " + json.dumps(data)
            value = row | {"run_id": key, "events": [event]}
            if problem in {"counter", "reverse", "boolean", "sse"}:
                value = deepcopy(row)
                value["run_id"] = key
                for item in value["events"]:
                    item["data"]["run_id"] = key
                first, second = value["events"][:2]
                assert first["kind"] == second["kind"] == "agent"
                if problem == "counter":
                    value["trace"]["sequence"] -= 1
                elif problem == "sse":
                    second["sse_id"] = first["sse_id"]
                elif problem == "boolean":
                    first["data"]["sequence"] = True
                    first["event_key"] = "agent:True"
                else:
                    for item, seq in ((first, 2), (second, 1)):
                        item["data"]["sequence"] = seq
                        item["event_key"] = f"agent:{seq}"
            await storage.store.aput(runs.RUNS, key, value)
            saved = await storage.store.aget(runs.RUNS, key)
            bad[key] = deepcopy(value), saved.updated_at

        recovered = await runs.restore_runs(storage, None)
        assert set(recovered) == {run.id} and recovered[run.id].waiting
        for key, (original, updated_at) in bad.items():
            saved = await storage.store.aget(runs.RUNS, key)
            assert saved.value == original and saved.updated_at == updated_at
        stopped = [e for e in run_logs() if e["stage"] == "checkpoint" and e["status"] == "stopped"]
        assert sorted(e["run_id"] for e in stopped) == sorted(bad)
        assert private not in caplog.text
        assert model.ainvoke.await_count == 1 and not bank.sent
        await recovered[run.id].cancel()

    asyncio.run(scenario())
