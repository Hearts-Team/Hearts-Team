"""실행 기록, 그래프 체크포인트와 실시간 전송의 경계를 확인한다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import AgentEventType, ApprovalStatus
from app.runtime import runs
from app.runtime.events import EventHistory, RunEvent
from app.runtime.router import events

from .run_helpers import Bank, call, question, script, start, until, use
from .test_result_recovery import interrupt


@pytest.mark.parametrize("mode", ["normal", "suspend", "lost-ack"])
def test_wait_is_saved_before_publication(monkeypatch, mode):
    model = script([question()])
    use(monkeypatch, model)

    async def scenario():
        storage = runs.memory_storage()
        entered, release = asyncio.Event(), asyncio.Event()
        put = type(storage.store).aput

        async def delay(store, namespace, key, value, *args, **kwargs):
            first = namespace == runs.RUNS and value.get("waiting") and not entered.is_set()
            if first:
                entered.set()
                await release.wait()
            await put(store, namespace, key, value, *args, **kwargs)
            if first and mode == "lost-ack":
                raise TimeoutError

        monkeypatch.setattr(type(storage.store), "aput", delay)
        run = start(storage)
        await entered.wait()
        try:
            assert not run.waiting and run.pending_question is None
            assert all(e.kind != "clarification" for e in run.events.saved)
            if mode == "suspend":
                stopping = asyncio.create_task(run.suspend())
                await until(lambda: run.worker.cancelling())
        finally:
            release.set()
        if mode == "suspend":
            await stopping
        else:
            await run.worker
            assert run.pending_question and run.events.saved[-1].kind == "clarification"
            await run.suspend()
        stored = (await storage.store.aget(runs.RUNS, str(run.id))).value
        assert stored["waiting"]
        assert all(isinstance(e, str) for e in stored["events"])
        (event,) = [
            e.model_dump(mode="json")
            for e in runs.read_events(stored["events"])
            if e.kind == "clarification"
        ]
        assert event["data"] == {
            "run_id": str(run.id),
            "question_id": stored["clarification"]["question_id"],
        }
        restored = (await runs.restore_runs(storage, None))[run.id]
        assert restored.pending_question.model_dump(mode="json") == stored["clarification"]
        assert restored.events.saved[-1].model_dump(mode="json") == event
        assert model.ainvoke.await_count == 1
        await restored.cancel()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_legacy_record_and_graph_resume_at_the_same_tool_result(monkeypatch):
    bank = Bank()
    model = script([call(amount=1)])
    use(monkeypatch, model, bank.spec())

    async def scenario():
        storage = runs.memory_storage()
        run = start(storage)
        await run.worker
        assert run.waiting
        boundary = len(run.events)
        key = str(run.id)
        entered = asyncio.Event()

        async def pause(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        model.ainvoke.side_effect = pause
        original = runs.Run.capture_progress

        def legacy_progress(self):
            progress = original(self)
            progress.pop("last_sse_id")
            progress["event_offset"] = boundary
            assert all(item.startswith("data: ") for item in progress["events"])
            return progress

        with monkeypatch.context() as legacy:
            legacy.setattr(runs.Run, "capture_progress", legacy_progress)
            assert run.decide(ApprovalStatus.APPROVED)
            await interrupt(run, entered)
        saved = (await storage.store.aget(runs.RUNS, key)).value
        assert saved["events"][-1].startswith("event: approval\n")
        saved.pop("last_sse_id")
        await storage.store.aput(runs.RUNS, key, saved)
        use(monkeypatch, script("완료"), bank.spec())
        restored = (await runs.restore_runs(storage, None))[run.id]
        await restored.worker
        assert restored.view().status == "completed"
        assert restored.summary.tool_calls == len(bank.sent) == 1
        assert restored.events[:boundary] == run.events[:boundary]
        assert sum(e.data.get("event_type") == "tool_completed" for e in restored.events.saved) == 1
        assert [e.seq for e in restored.events.saved] == list(range(1, len(restored.events) + 1))

    asyncio.run(scenario())


def test_two_newer_checkpoints_keep_both_tool_results_before_question(monkeypatch):
    async def scenario():
        storage = runs.memory_storage()
        run = None
        for call_id in ("first", "second"):
            model = script([call("look", call_id)])
            invoke = model.ainvoke
            entered = asyncio.Event()

            async def pause(*args, **kwargs):
                if invoke.await_count:
                    entered.set()
                    await asyncio.Future()
                return await invoke(*args, **kwargs)

            model.ainvoke = pause
            use(monkeypatch, model)
            run = (
                start(storage) if run is None else (await runs.restore_runs(storage, None))[run.id]
            )
            await interrupt(run, entered)

        final = script([question()])
        use(monkeypatch, final)
        restored = (await runs.restore_runs(storage, None))[run.id]
        await restored.worker
        assert restored.pending_question and restored.trace.tool_calls == 2
        messages = final.ainvoke.await_args.args[0]
        assert [m.tool_call_id for m in messages if m.type == "tool"] == ["first", "second"]
        saved = (await storage.store.aget(runs.RUNS, str(run.id))).value["events"]
        saved = [item.model_dump(mode="json") for item in runs.read_events(saved)]
        assert [e["seq"] for e in saved] == list(range(1, len(saved) + 1))
        assert sum(e["data"].get("event_type") == "tool_completed" for e in saved) == 2
        assert saved[-1]["kind"] == "clarification"
        assert saved[-1]["data"]["question_id"] == str(restored.pending_question.question_id)
        await restored.cancel()

    asyncio.run(scenario())


def test_voice_is_not_stored_and_does_not_cut_off_later_events(monkeypatch):
    use(monkeypatch, script([question()]))

    async def scenario():
        run = start(runs.memory_storage())
        await run.worker
        before = len(run.events.saved)
        run._voice("sentence", sentence_id=1, text="음성 원문")
        run._voice("audio", sentence_id=1, audio="음성 조각")
        # 마지막 두 프레임이 음성인 채로 재시작해도 다음 사건 번호를 재사용하지 않는다.
        voice_tail = run._recovery_record().model_dump(mode="json")
        run._search_progress(runs.web_search.SearchPreview(status="searching", query="검색"))
        record = run._recovery_record().model_dump(mode="json")
        progress = run.capture_progress()
        assert progress["event_offset"] == run._event_offset
        assert record["sse_ids"][-1] == progress["sse_ids"][-1] == before + 3
        assert record["events"][-1] == progress["events"][-1]
        saved = runs.RunRecord.model_validate(record).events
        assert saved[-1].kind == "search"
        assert saved[-1].seq == before + 1
        assert "음성" not in str(record["events"]) + str(progress["events"])
        assert len(run.events) == before + 3
        stream = run.stream(before)
        for index, name in enumerate(("sentence", "audio", "search"), before + 1):
            frame = await anext(stream)
            assert frame.startswith(f"id: {index}\nevent: {name}\ndata: ")
            assert "event_key" not in frame and '"seq"' not in frame
        await stream.aclose()
        for saved in (voice_tail, record):
            restored = runs.Run.from_record(runs.RunRecord.model_validate(saved), None, run.storage)
            if saved is voice_tail:
                restored.restore_progress(progress)
            assert len(restored.events) == before + 1
            assert restored.events.last_sse_id == before + 3
            assert "음성" not in "".join(restored.events)
            for last_id in (before, before + 1, before + 2):
                resumed = (await events(restored, last_id)).body_iterator
                frame = await asyncio.wait_for(anext(resumed), 1)
                assert frame == f"id: {before + 3}\n{run.events[-1]}\n\n"
                await resumed.aclose()
            restored._search_progress(runs.web_search.SearchPreview(status="ready", query="검색"))
            assert restored.events.saved[-1].sse_id == before + 4
        await run.cancel()

    asyncio.run(scenario())


def test_merge_rejects_conflicts_and_gaps_without_partial_publication():
    run_id, task_id = uuid4(), uuid4()
    history = EventHistory(run_id, task_id)

    def approval(seq, owner=run_id, approval_id=None):
        return RunEvent.create(
            seq, "approval", {"run_id": str(owner), "approval_id": str(approval_id or uuid4())}
        )

    first, second, third = [approval(i) for i in range(1, 4)]
    history.extend([first])
    for batch in (
        [third],
        [second, approval(3, approval_id=second.data["approval_id"])],
        [approval(2, approval_id=first.data["approval_id"])],
        [approval(1)],
        [first, first],
        [second, approval(3, owner=uuid4())],
    ):
        with pytest.raises(ValueError):
            history.extend(batch)
        assert history.saved == history.frames == [first]
    history.extend([first, second, third])
    history.extend([second, third])
    assert history.saved == history.frames == [first, second, third]


@pytest.mark.parametrize("committed", [True, False])
def test_approval_stays_hidden_until_lost_write_is_resolved(monkeypatch, committed):
    bank = Bank()
    model = script([call(amount=3)])
    use(monkeypatch, model, bank.spec())
    monkeypatch.setattr(runs, "ANSWER_RECHECK_SECONDS", 0)

    async def scenario():
        storage = runs.memory_storage()
        put, get = type(storage.store).aput, type(storage.store).aget
        failed, readable = asyncio.Event(), asyncio.Event()
        writes = []

        async def lost(store, namespace, key, value, *args, **kwargs):
            if namespace == runs.RUNS and value.get("waiting"):
                writes.append(value)
                if committed:
                    await put(store, namespace, key, value, *args, **kwargs)
                raise TimeoutError
            await put(store, namespace, key, value, *args, **kwargs)

        async def read(store, namespace, key, *args, **kwargs):
            if namespace == runs.RUNS and writes:
                if not failed.is_set():
                    failed.set()
                    raise TimeoutError
                await readable.wait()
            return await get(store, namespace, key, *args, **kwargs)

        monkeypatch.setattr(type(storage.store), "aput", lost)
        monkeypatch.setattr(type(storage.store), "aget", read)
        run = start(storage)
        await failed.wait()
        try:
            assert not run.waiting and not run.active and run.approval is None
            assert not run.decide(ApprovalStatus.APPROVED)
            assert not any(e.kind == "approval" for e in run.events.saved)
        finally:
            readable.set()
        await run.worker
        assert len(writes) == model.ainvoke.await_count == 1 and not bank.sent
        notices = [e.data for e in run.events.saved if e.kind == "approval"]
        if committed:
            assert run.waiting and run.approval
            assert notices == [
                {"run_id": str(run.id), "approval_id": str(run.approval.approval_id)}
            ]
            await run.cancel()
        else:
            assert not notices and not run.waiting and run.result.status == "failed"

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_reconnect_before_graph_restore_skips_only_delivered_checkpoint_events(monkeypatch):
    model = script([question()])
    use(monkeypatch, model)

    async def scenario():
        run = start(runs.memory_storage())
        await run.worker
        base = run.events.last_sse_id
        restored = runs.Run.from_record(run._recovery_record(), None, run.storage)
        run.trace.emit(AgentEventType.MODEL_STARTED, call_index=2)
        run.trace.emit(AgentEventType.MODEL_COMPLETED, call_index=2)
        run._search_progress(runs.web_search.SearchPreview(status="searching", query="검색"))
        progress = run.capture_progress()
        assert progress["last_sse_id"] == base + 3

        # 한 구독자는 검색 직전까지 수신했다. 다른 구독자의 위치는 복원 가능한 범위를 넘었다.
        partial = (await events(restored, base + 2)).body_iterator
        ahead = (await events(restored, base + 99)).body_iterator
        waiting = asyncio.create_task(anext(partial))
        await asyncio.sleep(0)
        assert not waiting.done()
        restored.trace.restore_progress(progress)
        restored.trace.restore_progress(progress)
        restored._search_progress(runs.web_search.SearchPreview(status="ready", query="검색"))
        assert await waiting == f"id: {base + 3}\n{run.events[-1]}\n\n"
        live = f"id: {base + 4}\n{restored.events[-1]}\n\n"
        assert await anext(partial) == live
        assert await anext(ahead) == live
        await partial.aclose()
        await ahead.aclose()
        assert model.ainvoke.await_count == 1
        await run.cancel()

    asyncio.run(asyncio.wait_for(scenario(), 5))
