"""추가 질문은 원 실행의 조회 범위를 한 번만 확정한다."""

import asyncio
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.contracts import ClarificationAnswer, Task, TaskStatus
from app.runtime import read_loop
from app.runtime.read_loop import run_read_request
from app.runtime.trace import RunTrace

from .run_helpers import call, new_scope, script
from .test_read_request import catalog


class Inquiry:
    def __init__(self):
        self.task = Task(task_id=uuid4(), scope=new_scope(), source="user", goal="상품 확인해 줘")
        part = {"text": self.task.goal, "choices": ["가격"], "remainder": "none"}
        self.model = script([call("ReadPlan", parts=[part])])
        self.events, self.reads = [], []
        self.revision = 1
        self.price = "ask"

    async def start(self, *, dependent=False, trace=None):
        data = catalog(self.task, self.reads)
        price, _, stock = data["options"]
        data["options"] = [
            replace(
                price,
                key="price",
                match=lambda task, text: self.price,
                revision=lambda: self.revision,
            ),
            replace(stock, match=lambda task, text: "ask", after=("price",) if dependent else ()),
        ]
        return await run_read_request(
            self.task,
            self.model,
            **data,
            max_model_calls=1,
            trace=trace,
            on_event=self.events.append if trace is None else None,
        )


def choose(pending, label):
    question = pending.question
    option = next(item for item in question.preview.options if item.label == label)
    return ClarificationAnswer(question_id=question.question_id, option_id=option.id)


def test_only_original_question_can_resume_once_and_override_model_selection():
    inquiry = Inquiry()

    async def scenario():
        report = await inquiry.start()
        assert report.result.status == TaskStatus.WAITING_CLARIFICATION
        assert not report.items and not inquiry.reads
        pending = report.pending
        assert pending.question.preview.kind == "single_choice"
        labels = [option.label for option in pending.question.preview.options]
        assert labels == ["가격", "재고", "조회하지 않기"]
        assert inquiry.events[-1].event_type == "model_completed"
        task, run_id = inquiry.task, pending.run_id
        answer = choose(pending, "재고")
        for invalid in (
            (task, uuid4(), answer),
            (task.model_copy(update={"scope": new_scope()}), run_id, answer),
            (task.model_copy(update={"task_id": uuid4()}), run_id, answer),
            (task, run_id, answer.model_copy(update={"question_id": uuid4()})),
            (task, run_id, answer.model_copy(update={"option_id": "unknown"})),
            (task, run_id, ClarificationAnswer(question_id=answer.question_id, text="재고")),
        ):
            with pytest.raises(ValueError):
                await pending.answer(*invalid)
        assert not inquiry.reads

        replies = await asyncio.gather(
            pending.answer(task, run_id, answer),
            pending.answer(task, run_id, answer),
            return_exceptions=True,
        )
        assert sum(isinstance(r, ValueError) for r in replies) == 1
        accepted = next(r for r in replies if not isinstance(r, ValueError))
        assert accepted.pending is None and accepted.result.status == TaskStatus.COMPLETED
        assert accepted.result.message == "4개"
        assert inquiry.reads == ["private-stock"]
        assert inquiry.model.ainvoke.await_count == 1
        assert {event.run_id for event in inquiry.events} == {run_id}
        assert [event.event_type for event in inquiry.events] == [
            "task_started",
            "model_started",
            "model_completed",
            "tool_started",
            "tool_completed",
            "task_completed",
        ]
        assert inquiry.events[-1].model_calls == inquiry.events[-1].tool_calls == 1

    asyncio.run(scenario())


def test_declining_consumes_question_without_starting_any_lookup():
    inquiry = Inquiry()

    async def scenario():
        pending = (await inquiry.start()).pending
        decline = choose(pending, "조회하지 않기")
        report = await pending.answer(inquiry.task, pending.run_id, decline)
        assert report.result.status == TaskStatus.CANCELLED and report.pending is None
        with pytest.raises(ValueError):
            await pending.answer(inquiry.task, pending.run_id, choose(pending, "가격"))
        assert inquiry.events[-1].event_type == "task_cancelled"
        assert not inquiry.reads and inquiry.model.ainvoke.await_count == 1

    asyncio.run(scenario())


def test_only_one_start_per_trace():
    inquiry = Inquiry()

    async def scenario():
        trace = RunTrace(inquiry.task, inquiry.events.append)
        results = await asyncio.gather(
            inquiry.start(trace=trace), inquiry.start(trace=trace), return_exceptions=True
        )
        assert sum(isinstance(r, ValueError) for r in results) == 1
        pending = next(r.pending for r in results if not isinstance(r, ValueError))
        result = await pending.answer(inquiry.task, trace.run_id, choose(pending, "가격"))
        assert result.result.status == TaskStatus.COMPLETED
        assert trace.model_calls == trace.tool_calls == inquiry.model.ainvoke.await_count == 1
        assert inquiry.reads == ["private-product"]

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["expired", "cancelled"])
def test_owner_closes_unanswered_question_once(action, monkeypatch):
    inquiry = Inquiry()

    async def scenario():
        from datetime import timedelta

        from app.runtime import clarification

        if action == "expired":
            monkeypatch.setattr(clarification, "CLARIFICATION_TTL", timedelta(0))
        pending = (await inquiry.start()).pending
        answer = choose(pending, "가격")
        if action == "expired":
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        else:
            pending.cancel()
        assert pending.question.status == action
        pending.cancel()
        with pytest.raises(ValueError):
            await pending.answer(inquiry.task, pending.run_id, answer)
        assert (
            not inquiry.reads and sum(e.event_type == "task_cancelled" for e in inquiry.events) == 1
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("stop", ["cancel", "expire"])
def test_stopped_or_expired_question_cannot_resume(stop, monkeypatch):
    inquiry = Inquiry()

    async def scenario():
        trace = RunTrace(inquiry.task, inquiry.events.append)
        pending = (await inquiry.start(trace=trace)).pending
        if stop == "cancel":
            trace.stop_requested.set()
            expected = asyncio.CancelledError
        else:
            clock = Mock()
            clock.now.return_value = pending.question.expires_at
            monkeypatch.setattr(read_loop, "datetime", clock)
            expected = ValueError
        with pytest.raises(expected):
            await pending.answer(inquiry.task, trace.run_id, choose(pending, "가격"))
        assert not inquiry.reads and inquiry.model.ainvoke.await_count == 1
        assert trace.model_calls == 1 and trace.tool_calls == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["unchanged", "denied", "revoked", "revised"])
def test_choice_requires_authorized_and_current_prerequisite(change):
    inquiry = Inquiry()
    inquiry.price = "denied" if change == "denied" else "allowed"

    async def scenario():
        report = await inquiry.start(dependent=True)
        assert not inquiry.reads
        if change == "denied":
            assert report.pending is None and report.result.status == TaskStatus.FAILED
            return
        pending = report.pending
        labels = [option.label for option in pending.question.preview.options]
        assert labels == ["가격 · 재고", "조회하지 않기"]
        if change == "revoked":
            inquiry.price = "denied"
        elif change == "revised":
            inquiry.revision += 1
        answer = choose(pending, "가격 · 재고")
        resumed = await pending.answer(inquiry.task, pending.run_id, answer)
        assert resumed.pending is None
        if change == "unchanged":
            assert resumed.result.status == TaskStatus.COMPLETED
            assert inquiry.reads == ["private-product", "private-stock"]
            assert inquiry.events[-1].tool_calls == 2
        else:
            assert resumed.result.status == TaskStatus.FAILED
            assert not inquiry.reads and inquiry.events[-1].tool_calls == 0

    asyncio.run(scenario())
    assert inquiry.model.ainvoke.await_count == 1
