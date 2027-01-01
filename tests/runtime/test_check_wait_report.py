"""통화가 끝날 때까지 자리를 비우고 기다렸다가 결과를 한 번만 알린다. 일정도 같은 실행에서 한 번만 옮긴다."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from app.contracts.booking import CallEvidence
from app.contracts.proactivity import HandoffKey
from app.runtime import check_delivery, check_rechecks, checkpoint, runs
from app.runtime.check_delivery import CheckDelivery
from app.runtime.runs import MAX_ACTIVE, run_capacity
from mocks.check_fixtures import enable_execution

from .check_fakes import CheckExample
from .check_helpers import delivery_for
from .run_helpers import call, until
from .test_check_acceptance import serve
from .test_check_end_recovery import closed_result
from .test_check_execution import SLOT, approve, prepare, start, submit_approval
from .test_check_models import use_model_route


class Waiting:
    """발신은 접수만 확인된다. 보고는 시험이 정한 때에 도착한다."""

    def __init__(self, monkeypatch):
        self.scene = CheckExample()
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.actions = []
        self.monkeypatch = monkeypatch
        self.execution = replace(
            enable_execution(self.scene, report=lambda _: None), wait_report=self.wait
        )
        # 통화를 기다리는 시간은 가상 시계에서만 흐른다.
        monkeypatch.setattr("app.runtime.check_execution.sleep", self.skip)

    async def skip(self, seconds):
        self.scene.clock += timedelta(seconds=seconds)

    async def wait(self, action):
        self.actions.append(action)
        self.started.set()
        await self.release.wait()

    def answer(self, kind):
        """문의에 대한 답. 문의에는 확정 시각이 없으므로 승인 뒤 언제든 도착할 수 있다."""
        (action,) = self.actions
        report = CallEvidence.model_validate(
            self.scene.raw["inquiry_report"] | {"operation_id": action.operation_id}
        )
        if kind != "answered":
            report = report.model_copy(update={"answer": kind, "alternatives": ()})
        self.scene.phone.publish(action, report)

    def publish(self):
        # 확정 10:30:59, 확정 마감 10:31, 보고 수신 10:32, 일정 반영 마감 10:40
        self.scene.clock = self.scene.dial_before + timedelta(minutes=1)
        (action,) = self.actions
        report = CallEvidence.model_validate(self.scene.raw["report"])
        self.scene.phone.publish(
            action, report.model_copy(update={"operation_id": action.operation_id})
        )

    def serve(self, model, storage=None):
        return serve(
            self.monkeypatch,
            self.scene,
            model,
            storage or checkpoint.memory_storage(),
            execution=self.execution,
        )


def _run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), 12))


def test_report_during_the_wait_moves_the_entry_in_the_same_run(monkeypatch, run_logs):
    case = Waiting(monkeypatch)
    scene = case.scene
    model = prepare()

    async def scenario():
        async with case.serve(model) as (client, checks):
            run = await start(client, checks, scene)
            asked = model.ainvoke.await_count
            await submit_approval(client, run)
            await case.started.wait()
            # 통화 중에는 실행 자리를 차지하지 않고, 끝났다고 말하지도 않는다.
            assert not run.active
            view = (await client.get(f"/api/runs/{run.id}")).json()
            assert view["status"] == "running" and not view.get("booking_result")
            assert scene.resources.update_calls == 0
            recover, held = scene.phone.recover, []

            async def read_with_slot(action):
                held.append(run.active)
                return await recover(action)

            monkeypatch.setattr(scene.phone, "recover", read_with_slot)
            case.publish()
            case.release.set()
            await run.worker
            closed = await closed_result(checks, run)
            assert closed.result_version == 1 and closed.status == "completed"
            assert closed.booking_result.calendar == "updated"
            assert closed.execution.phone.reads == 1
            # 기다린 뒤에는 다른 실행과 같은 한도 안에서 이어 가야 한다.
            assert held == [True]
            assert not any(e["stage"] == "slot_reacquire_wait" for e in run_logs())
            waits = [e for e in run_logs() if e["stage"] == "phone_result_wait"]
            assert [e["status"] for e in waits] == ["started", "completed"]
            assert waits[0]["call_id"] == waits[1]["call_id"]
            assert scene.phone.dial_count == scene.resources.update_calls == 1
            # 확정된 구간은 서버가 대조했다. 모델은 승인안을 만든 뒤로 부르지 않는다.
            assert model.ainvoke.await_count == asked

    _run(scenario)


def test_preapproval_slot_deadline_is_not_a_user_cancellation(monkeypatch, run_logs):
    case = Waiting(monkeypatch)

    async def scenario():
        async with case.serve(prepare()) as (client, checks):
            run = await start(client, checks, case.scene)
            expired = AsyncMock()
            monkeypatch.setattr(run, "expire_unsent", expired)
            capacity = run_capacity()
            held = [capacity.reserve() for _ in range(MAX_ACTIVE)]
            try:
                assert not await run.resume_check_before(run.now() + timedelta(milliseconds=20))
                expired.assert_awaited_once_with()
                begin, end = [e for e in run_logs() if e["stage"] == "slot_reacquire_wait"]
                assert begin["call_id"] == end["call_id"]
                assert (begin["status"], end["status"]) == ("started", "failed")
                assert end["error_code"] == "TIMEOUT"
                case.scene.assert_read_only()
            finally:
                if run._slot is not None:
                    run._release(run._slot)
                for slot in held:
                    capacity.release(slot)

    _run(scenario)


@pytest.mark.parametrize("when", ["full", "slot-timeout", "calendar-expired", "read-expired"])
def test_pending_report_has_separate_slot_and_read_deadlines(monkeypatch, when, run_logs):
    case = Waiting(monkeypatch)
    scene = case.scene
    model = prepare([call("update_booking_calendar", "write", **SLOT)])

    async def scenario():
        async with case.serve(model) as (client, checks):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            await case.started.wait()
            calls = model.ainvoke.await_count
            recover = AsyncMock(wraps=scene.phone.recover)
            monkeypatch.setattr(scene.phone, "recover", recover)
            case.publish()
            if when == "slot-timeout":
                monkeypatch.setattr(runs, "REPORT_SLOT_TIMEOUT_SECONDS", 0.1)
            scene.clock = {
                "full": scene.calendar_before - timedelta(seconds=0.1),
                "slot-timeout": scene.clock,
                "calendar-expired": scene.calendar_before,
                "read-expired": run.check.execution.phone.recheck.available_until,
            }[when]
            capacity = run_capacity()
            held = [capacity.reserve() for _ in range(MAX_ACTIVE)]
            reserve = Mock(wraps=capacity.reserve)
            monkeypatch.setattr(capacity, "reserve", reserve)
            try:
                case.release.set()
                await asyncio.wait_for(asyncio.shield(run.worker), 2)
                assert run._slot is None and capacity.full
                # 이미 마감된 실행은 대기열에도 들어가지 않는다.
                assert reserve.call_count == (0 if when.endswith("-expired") else 1)
                waits = [e for e in run_logs() if e["stage"] == "slot_reacquire_wait"]
                if when.endswith("-expired"):
                    assert not waits
                else:
                    begin, end = waits
                    assert (begin["status"], end["status"]) == ("started", "failed")
                    assert begin["call_id"] == end["call_id"] and end["error_code"] == "TIMEOUT"
                    report = [e for e in run_logs() if e["stage"] == "phone_result_wait"]
                    assert report[-1]["sequence"] < begin["sequence"]
                next_slot = capacity.reserve()
                held.append(next_slot)
                capacity.release(held.pop(0))
                assert next_slot.is_set()
            finally:
                for slot in held:
                    capacity.release(slot)
            closed = await closed_result(checks, run)
            assert model.ainvoke.await_count == calls
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            if when == "read-expired":
                recover.assert_not_awaited()
                assert closed.execution.phone.reads == 0
                assert closed.booking_result.outcome == "UNKNOWN"
            else:
                recover.assert_awaited_once_with(case.actions[0])
                assert closed.execution.phone.reads == 1 and not closed.recheck
                assert closed.status == "partial_failed"
                assert closed.booking_result.outcome == "CONFIRMED"
                assert closed.booking_result.calendar == "failed"

    _run(scenario)


@pytest.mark.parametrize("boundary", ["claim", "record", "read-expired"])
def test_pending_read_checks_its_own_deadline_at_save(monkeypatch, boundary):
    case = Waiting(monkeypatch)
    scene = case.scene
    model = prepare("조회 마감")

    async def scenario():
        async with case.serve(model) as (client, checks):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            await case.started.wait()
            case.publish()
            save = checks.ledger.save_execution

            async def cross_deadline(*args, **kwargs):
                phone = run.check.execution.phone
                if boundary == "claim" or phone.reads:
                    scene.clock = (
                        phone.recheck.available_until
                        if boundary == "read-expired"
                        else scene.calendar_before
                    )
                return await save(*args, **kwargs)

            monkeypatch.setattr(checks.ledger, "save_execution", cross_deadline)
            recover = AsyncMock(wraps=scene.phone.recover)
            monkeypatch.setattr(scene.phone, "recover", recover)
            case.release.set()
            await run.worker
            closed = await closed_result(checks, run)
            recover.assert_awaited_once_with(case.actions[0])
            assert closed.execution.phone.reads == 1
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            if boundary == "read-expired":
                assert closed.booking_result.outcome == "UNKNOWN"
                assert closed.recheck.stopped == "expired"
            else:
                assert closed.booking_result.outcome == "CONFIRMED"
                assert closed.booking_result.calendar == "failed"

    _run(scenario)


def test_busy_readers_defer_the_original_call_without_spending_an_attempt(monkeypatch):
    case = Waiting(monkeypatch)
    scene = case.scene
    monkeypatch.setattr(check_rechecks, "_MAX_READS", 1)
    provider = delivery_for(scene)
    # 시계를 일정 마감으로 옮긴다. 그사이 알림을 미루는 기한까지 지난 것으로 보지 않게 한다.
    monkeypatch.setattr(check_delivery, "_CALL_LIMIT", timedelta(hours=1))

    async def scenario():
        async with case.serve(prepare("대기")) as (client, checks):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            await case.started.wait()
            case.publish()
            scene.clock = scene.calendar_before
            with checks.rechecks.pending_read() as allowed:
                assert allowed
                case.release.set()
                await run.worker
                first = await closed_result(checks, run)
                assert first.booking_result.outcome == "UNKNOWN"
                assert first.recheck.attempts == 0 and first.execution.phone.reads == 0
                # 아직 읽지 못했을 뿐이다. 확인하지 못했다고 먼저 알리지 않는다.
                delivery = CheckDelivery(checks, provider)
                await delivery.drain_once()
                provider.handoff.submit.assert_not_awaited()
            await checks.rechecks.drain_once()
            final = await closed_result(checks, run)
            await delivery.drain_once()
            key = HandoffKey(
                kind="result", reference_id=run.id, result_version=final.result_version
            )
            assert provider.handoff.accepted == [(scene.scope, key)]
            assert final.booking_result.outcome == "CONFIRMED"
            assert final.booking_result.calendar == "failed"
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    _run(scenario)


@pytest.mark.parametrize("deadline", ["calendar", "read"])
def test_report_deadline_passed_during_minimum_interval(monkeypatch, deadline, run_logs):
    case = Waiting(monkeypatch)
    scene = case.scene

    async def scenario():
        async with case.serve(prepare("대기 종료")) as (client, checks):
            run = await start(client, checks, scene)

            async def oversleep(seconds):
                scene.clock = (
                    scene.calendar_before
                    if deadline == "calendar"
                    else run.check.execution.phone.recheck.available_until
                )

            monkeypatch.setattr("app.runtime.check_execution.sleep", oversleep)
            await approve(client, run)
            closed = await closed_result(checks, run)
            assert closed.execution.phone.reads == (1 if deadline == "calendar" else 0)
            assert not case.actions
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            begin, end = [e for e in run_logs() if e["stage"] == "phone_result_wait"]
            assert begin["call_id"] == end["call_id"]
            assert (end["status"], end["error_code"]) == ("failed", "TIMEOUT")

    _run(scenario)


@pytest.mark.parametrize("ending", ["no-report", "error", "too-long"])
def test_missing_report_ends_truthfully_and_later_report_never_writes(
    monkeypatch, ending, run_logs
):
    case = Waiting(monkeypatch)
    scene = case.scene
    model = prepare("기다렸지만 보고가 없었어요.")

    async def wait(action):
        case.actions.append(action)
        if ending == "error":
            raise ConnectionError("비공개 원문")
        if ending == "too-long":
            # 일정 반영 마감이 지나면 기다림도 끝난다. 시계가 멈춘 만큼만 실제로 기다린다.
            await asyncio.Event().wait()

    case.execution = replace(case.execution, wait_report=wait)
    if ending == "too-long":

        async def nearly(seconds):
            scene.clock = scene.calendar_before - timedelta(seconds=0.2)

        monkeypatch.setattr("app.runtime.check_execution.sleep", nearly)

    async def scenario():
        async with case.serve(model) as (client, checks):
            run = await start(client, checks, scene)
            await approve(client, run)
            first = await closed_result(checks, run)
            assert first.booking_result.outcome == "UNKNOWN" and first.status == "failed"
            assert first.recheck and not first.recheck.stopped
            begin, end = [e for e in run_logs() if e["stage"] == "phone_result_wait"]
            assert begin["call_id"] == end["call_id"]
            assert end["status"] == ("completed" if ending == "no-report" else "failed")
            if ending == "too-long":
                assert end["error_code"] == "TIMEOUT"
                assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
                return
            case.publish()
            scene.clock = max(scene.clock, first.recheck.next_at)
            await checks.rechecks.drain_once()
            latest = await closed_result(checks, run)
            assert latest.booking_result.outcome == "CONFIRMED"
            assert latest.booking_result.calendar == "failed"
            assert "캘린더 수정 요청을 보내지 않았어요." in latest.booking_result.summary
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    _run(scenario)


@pytest.mark.parametrize("ending", ["cancel", "restart", "cancel-queued"])
def test_stopping_during_the_wait_neither_redials_nor_writes(monkeypatch, ending, run_logs):
    case = Waiting(monkeypatch)
    scene, storage = case.scene, checkpoint.memory_storage()
    model = prepare("통화 결과를 기다리고 있어요.")

    async def scenario():
        async with case.serve(model, storage) as (client, checks):
            run = await start(client, checks, scene)
            await submit_approval(client, run)
            await case.started.wait()
            if ending.startswith("cancel"):
                capacity = run_capacity()
                held = []
                try:
                    if ending == "cancel-queued":
                        held = [capacity.reserve() for _ in range(MAX_ACTIVE)]
                        case.release.set()
                        await until(lambda: run._slot is not None and not run.active)
                    view = (await client.post(f"/api/runs/{run.id}/cancel")).json()
                    assert view["status"] == "cancelled" and run._slot is None
                    slots = [e for e in run_logs() if e["stage"] == "slot_reacquire_wait"]
                    if ending == "cancel-queued":
                        begin, end = slots
                        assert begin["call_id"] == end["call_id"]
                        assert (begin["status"], end["status"]) == ("started", "cancelled")
                    else:
                        assert not slots
                finally:
                    for slot in held:
                        capacity.release(slot)
        case.publish()
        if ending == "restart":
            again = AsyncMock()
            case.execution = replace(case.execution, wait_report=again)
        async with case.serve(model, storage) as (client, checks):
            for restored in tuple(checks.runs.values()):
                await restored.worker
            closed = await closed_result(checks, run)
            if closed.recheck and not closed.recheck.stopped:
                scene.clock = max(scene.clock, closed.recheck.next_at)
                await checks.rechecks.drain_once()
                closed = await closed_result(checks, run)
            assert closed.booking_result.outcome == "CONFIRMED"
            assert closed.booking_result.calendar == "failed"
            assert (closed.status == "cancelled") == ending.startswith("cancel")
            waits = [e for e in run_logs() if e["stage"] == "phone_result_wait"]
            assert [e["status"] for e in waits] == [
                "started",
                "completed" if ending == "cancel-queued" else "cancelled",
            ]
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0
            if ending == "restart":
                # 발신을 접수한 서버만 기다린다. 복원한 실행은 같은 통화를 다시 기다리지 않는다.
                again.assert_not_awaited()

    _run(scenario)


def test_restart_during_read_only_recovery_preserves_the_attempt_and_skips_the_model(monkeypatch):
    case = Waiting(monkeypatch)
    scene, storage = case.scene, checkpoint.memory_storage()
    model = prepare("결과 확인 중")
    reading = asyncio.Event()

    async def interrupted(action):
        reading.set()
        await asyncio.Event().wait()

    async def scenario():
        with monkeypatch.context() as patch:
            patch.setattr(runs, "REPORT_SLOT_TIMEOUT_SECONDS", 0)
            patch.setattr(scene.phone, "recover", interrupted)
            async with case.serve(model, storage) as (client, checks):
                run = await start(client, checks, scene)
                await submit_approval(client, run)
                await case.started.wait()
                calls = model.ainvoke.await_count
                case.release.set()
                await reading.wait()
                assert run.check.execution.phone.reads == 1 and not run.active

        async with case.serve(model, storage) as (_, checks):
            for restored in tuple(checks.runs.values()):
                await restored.worker
            closed = await closed_result(checks, run)
            assert model.ainvoke.await_count == calls
            assert closed.recheck.attempts == 1 and closed.recheck.next_at > scene.now()
            case.publish()
            scene.clock = max(scene.clock, closed.recheck.next_at)
            await checks.rechecks.drain_once()
            final = await closed_result(checks, run)
            assert final.booking_result.outcome == "CONFIRMED"
            assert final.booking_result.calendar == "failed"
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    _run(scenario)


@pytest.mark.parametrize("route", ["auto", "openai"])
@pytest.mark.parametrize(
    "answer,outcome", [("answered", "ANSWERED"), ("declined", "DECLINED"), (None, "UNKNOWN")]
)
def test_inquiry_is_told_once_after_the_call_and_never_to_the_model(
    monkeypatch, answer, outcome, route
):
    case = Waiting(monkeypatch)
    scene = case.scene
    model = prepare("쓰지 않는 답변")
    use_model_route(monkeypatch, model, route)

    async def scenario():
        storage = checkpoint.memory_storage()
        async with serve(
            monkeypatch, scene, model, storage, execution=case.execution, model_mode="openai"
        ) as (client, checks):
            run = await start(client, checks, scene)
            asked = model.ainvoke.await_count
            await submit_approval(client, run, "inquire_only")
            await case.started.wait()
            # 벨이 울리는 동안 실패한 결과를 보여 주면 사용자가 직접 전화해 같은 일을 두 번 한다.
            view = (await client.get(f"/api/runs/{run.id}")).json()
            assert view["status"] == "running" and not view.get("booking_result")
            assert view["message"] == "전화를 걸었고 답을 기다리고 있어요."
            assert "closed_check" not in await checks.ledger.body(run.id) and not run.active
            if answer:
                case.answer(answer)
            case.release.set()
            await run.worker
            closed = await closed_result(checks, run)
            assert closed.result_version == 1 and closed.booking_result.outcome == outcome
            # 통화의 답은 남은 판단이 없으면 모델에 보내지 않는다. 거절과 보고 없음도 같다.
            assert model.ainvoke.await_count == asked
            assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    _run(scenario)


@pytest.mark.parametrize("ending", ["slots-full", "restart", "restart-without-calls"])
def test_answer_read_without_a_slot_or_after_a_restart_never_reaches_the_model(monkeypatch, ending):
    case = Waiting(monkeypatch)
    scene, storage = case.scene, checkpoint.memory_storage()
    model = prepare("쓰지 않는 답변")

    async def scenario():
        async with case.serve(model, storage) as (client, checks):
            run = await start(client, checks, scene)
            asked = model.ainvoke.await_count
            await submit_approval(client, run, "inquire_only")
            await case.started.wait()
            if ending == "slots-full":
                monkeypatch.setattr(runs, "REPORT_SLOT_TIMEOUT_SECONDS", 0.1)
                capacity = run_capacity()
                held = [capacity.reserve() for _ in range(MAX_ACTIVE)]
                try:
                    case.answer("answered")
                    case.release.set()
                    await asyncio.wait_for(asyncio.shield(run.worker), 2)
                finally:
                    for slot in held:
                        capacity.release(slot)
                closed = await closed_result(checks, run)
                assert closed.result_version == 1 and closed.execution.phone.reads == 1
        if ending != "slots-full":
            if ending == "restart-without-calls":
                # 발신부 없이 켜진 서버도 이미 건 전화의 결과는 정리한다.
                case.execution = None
            async with case.serve(model, storage) as (_, checks):
                for restored in tuple(checks.runs.values()):
                    await restored.worker
                closed = await closed_result(checks, run)
                assert closed.booking_result.outcome == "UNKNOWN" and closed.execution.finished
                case.answer("answered")
                scene.clock = max(scene.clock, closed.recheck.next_at)
                await checks.rechecks.drain_once()
                closed = await closed_result(checks, run)
        assert closed.booking_result.outcome == "ANSWERED"
        assert model.ainvoke.await_count == asked
        assert scene.phone.dial_count == 1 and scene.resources.update_calls == 0

    _run(scenario)
