"""조회에 남은 문제와 대안 검토 필요성을 구분한다. 이 단계에서는 새 호출을 만들지 않는다."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.tools import tool

from app.contracts import Task, TaskStatus, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.core import gateway
from app.runtime import demo
from app.runtime.read_loop import run_read_request
from app.runtime.read_plan import ReadValue
from app.runtime.read_review import NoMatch, ReadCause
from app.runtime.trace import RunTrace

from .run_helpers import model_with, new_scope
from .test_read_choice import Inquiry, choose
from .test_read_request import catalog, part, plan


def task_for(text):
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal=text)


def broken_validator(_):
    raise ValueError("private-validator")


@pytest.mark.parametrize(
    "outcome,answer,expected,action",
    [
        (ToolOutcome.SUCCEEDED, lambda _: "확인", ReadCause.MET, "complete"),
        (ToolOutcome.SUCCEEDED, lambda _: NoMatch(), ReadCause.NO_MATCH, "replan"),
        (ToolOutcome.SUCCEEDED, lambda _: None, ReadCause.INSUFFICIENT_EVIDENCE, "replan"),
        (ToolOutcome.PARTIAL, lambda _: "무시", ReadCause.INSUFFICIENT_EVIDENCE, "replan"),
        (ToolOutcome.FAILED, lambda _: "무시", ReadCause.READ_FAILED, "replan"),
        (ToolOutcome.UNKNOWN, lambda _: NoMatch(), ReadCause.RESULT_UNKNOWN, "verify"),
        (ToolOutcome.SUCCEEDED, broken_validator, ReadCause.VALIDATION_FAILED, "stop"),
        (
            ToolOutcome.SUCCEEDED,
            lambda _: ReadValue("표시", ""),
            ReadCause.VALIDATION_FAILED,
            "stop",
        ),
    ],
)
def test_same_body_does_not_decide_failure_or_trigger_new_calls(
    monkeypatch, outcome, answer, expected, action
):
    task = task_for("가격 알려줘")
    reads, events = [], []
    data = catalog(task, reads, outcome=outcome)
    price = data["options"][0]
    data["options"][0] = replace(
        price,
        goal=replace(price.goal, answer=answer),
        replan_on=(ReadCause.NO_MATCH, ReadCause.INSUFFICIENT_EVIDENCE, ReadCause.READ_FAILED),
    )
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    model = model_with(plan(part(task.goal, "가격")))
    report = asyncio.run(run_read_request(task, model, **data, on_event=events.append))
    assert report.items[0].cause is expected
    assert report.review.action == action
    assert report.review.targets == (("item-1",) if action in ("verify", "replan") else ())
    assert report.review.basis.run_id == str(events[-1].run_id)
    assert report.result.status == (
        TaskStatus.COMPLETED if action == "complete" else TaskStatus.FAILED
    )
    assert reads == ["private-product"] and events[-1].tool_calls == 1
    assert invoke.await_count == model.ainvoke.await_count == events[-1].model_calls == 1
    assert "private-" not in str(report.review) + str(events) + report.result.message


@pytest.mark.parametrize("blocked", ["unregistered", "model_limit", "tool_limit", "stale", "scope"])
def test_only_current_authorized_alternatives_with_remaining_budget_are_considered(blocked):
    task = task_for("가격 알려줘")
    reads = []
    data = catalog(task, reads, outcome=ToolOutcome.FAILED)
    revision, allowed = 1, True
    data["options"][0] = replace(
        data["options"][0],
        revision=lambda: revision,
        match=lambda *_: "required" if allowed else "denied",
        replan_on=() if blocked == "unregistered" else (ReadCause.READ_FAILED,),
    )

    def finish(event):
        nonlocal revision, allowed
        if event.event_type == "task_failed":
            if blocked == "stale":
                revision += 1
            if blocked == "scope":
                allowed = False

    model = model_with(plan(part(task.goal, "가격")))
    report = asyncio.run(
        run_read_request(
            task,
            model,
            **data,
            on_event=finish,
            max_model_calls=1 if blocked == "model_limit" else 2,
            max_tool_calls=1 if blocked == "tool_limit" else 2,
        )
    )
    assert report.review.action == "stop" and not report.review.targets
    assert model.ainvoke.await_count == 1 and len(reads) == 1
    if blocked.endswith("_limit"):
        assert report.review.blocker is ReadCause.LIMIT
    assert report.items[0].cause is {
        "scope": ReadCause.SCOPE_CHANGED,
        "stale": ReadCause.STALE,
    }.get(blocked, ReadCause.READ_FAILED)


def test_shared_read_only_reconsiders_unmet_field_and_preserves_independent_answer():
    task = task_for("가격과 무게 알려줘")
    reads = []
    data = catalog(task, reads, outcome=ToolOutcome.PARTIAL)
    price, weight, _ = data["options"]
    data["options"][:2] = [
        replace(price, replan_on=(ReadCause.INSUFFICIENT_EVIDENCE,)),
        replace(weight, goal=replace(weight.goal, partial_answer=weight.goal.answer)),
    ]
    model = model_with(plan(part(task.goal, "무게", "가격")))
    report = asyncio.run(run_read_request(task, model, **data))
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert report.review.action == "replan" and report.review.targets == ("item-2",)
    assert [item.cause for item in report.items] == [ReadCause.MET, ReadCause.INSUFFICIENT_EVIDENCE]
    assert "2g" in report.result.message and "3원" not in report.result.message
    assert reads == ["private-product"]


def test_partial_response_cannot_prove_there_is_no_match():
    task = task_for("가격 알려줘")
    data = catalog(task, [], outcome=ToolOutcome.PARTIAL)
    price = data["options"][0]
    data["options"][0] = replace(
        price,
        goal=replace(price.goal, partial_answer=lambda _: NoMatch()),
        replan_on=(ReadCause.NO_MATCH,),
    )
    model = model_with(plan(part(task.goal, "가격")))
    report = asyncio.run(run_read_request(task, model, **data))
    assert report.items[0].cause is ReadCause.INSUFFICIENT_EVIDENCE
    assert report.review.action == "stop" and not report.review.targets


@pytest.mark.parametrize(
    "second,stale,action,targets",
    [
        (ToolOutcome.UNKNOWN, False, "verify", ("item-2",)),
        (ToolOutcome.UNKNOWN, True, "stop", ()),
        (ToolOutcome.FAILED, False, "replan", ("item-1", "item-2")),
    ],
)
def test_reverse_completion_preserves_item_order_and_prioritizes_unknown(
    second, stale, action, targets
):
    task = task_for("가격과 재고 알려줘")
    finished = []
    stock_done = asyncio.Event()
    stock_revision = 1

    def change(event):
        nonlocal stock_revision
        if (
            stale
            and event.event_type == "tool_completed"
            and event.tool_outcome == ToolOutcome.UNKNOWN
        ):
            stock_revision += 1

    @tool(response_format="content_and_artifact")
    async def lookup(key: str):
        """재고가 먼저 도착하는 가상 조회."""
        if key == "private-stock":
            finished.append("재고")
            stock_done.set()
            return "private", second
        await asyncio.wait_for(stock_done.wait(), timeout=2)
        finished.append("가격")
        return "private", ToolOutcome.FAILED

    data = catalog(task, [])
    data["tools"] = [ToolSpec(tool=lookup, needs_approval=False)]
    data["options"] = [
        replace(
            option,
            resource=option.goal.arguments["key"],
            replan_on=(ReadCause.READ_FAILED,),
            alternative_methods=("다른 상품 목록",) if second is ToolOutcome.UNKNOWN else (),
        )
        for option in data["options"]
    ]
    data["options"][2] = replace(data["options"][2], revision=lambda: stock_revision)
    model = model_with(plan(part(task.goal, "가격", "재고")))
    report = asyncio.run(run_read_request(task, model, **data, on_event=change))
    assert finished == ["재고", "가격"]
    assert stock_revision == (2 if stale else 1)
    assert report.review.action == action and report.review.targets == targets
    assert report.alternative is None
    assert "private" not in report.result.message
    assert model.ainvoke.await_count == 1


def test_failed_prerequisite_does_not_create_another_target():
    task = task_for("가격과 재고 알려줘")
    reads = []
    data = catalog(task, reads, outcome=ToolOutcome.FAILED)
    price, _, stock = data["options"]
    data["options"] = [
        replace(price, key="price", replan_on=(ReadCause.READ_FAILED,)),
        replace(stock, after=("price",), replan_on=(ReadCause.READ_FAILED,)),
    ]
    model = model_with(plan(part(task.goal, "재고", "가격")))
    report = asyncio.run(run_read_request(task, model, **data))
    assert [item.cause for item in report.items] == [ReadCause.PREREQUISITE, ReadCause.READ_FAILED]
    assert report.review.targets == ("item-2",) and reads == ["private-product"]


def test_result_unknown_cannot_be_registered_as_failure():
    task = task_for("가격 알려줘")
    data = catalog(task, [])
    data["options"][0] = replace(data["options"][0], replan_on=(ReadCause.RESULT_UNKNOWN,))
    model = model_with(plan(part(task.goal, "가격")))
    with pytest.raises(ValueError):
        asyncio.run(run_read_request(task, model, **data))
    model.ainvoke.assert_not_awaited()


@pytest.mark.parametrize("independent", [False, True])
def test_parent_change_also_withdraws_a_failed_child_from_replanning(independent):
    labels = ["재고", "가격", "무게"] if independent else ["재고", "가격"]
    task = task_for("와 ".join(labels) + " 알려줘")
    reads = []
    revision = 1
    data = catalog(task, reads)
    price, weight, stock = data["options"]
    data["options"] = [
        replace(price, key="price", revision=lambda: revision),
        replace(
            stock,
            after=("price",),
            goal=replace(stock.goal, answer=lambda _: NoMatch()),
            replan_on=(ReadCause.NO_MATCH,),
        ),
        weight,
    ]

    def change(event):
        nonlocal revision
        if event.event_type == "task_completed":
            revision += 1

    model = model_with(plan(part(task.goal, *labels)))
    report = asyncio.run(run_read_request(task, model, **data, on_event=change))
    assert revision == 2 and reads == ["private-product", "private-stock"]
    assert report.review.action == "stop" and not report.review.targets
    expected = [ReadCause.STALE, ReadCause.STALE]
    if independent:
        expected.append(ReadCause.MET)
        assert "2g" in report.result.message
    assert [item.cause for item in report.items] == expected
    assert "3원" not in report.result.message and "조건에 맞는" not in report.result.message


def test_model_failure_is_not_a_new_plan_and_never_replays():
    task = task_for("가격 알려줘")
    reads = []
    model = model_with(RuntimeError("private-provider"), plan(part(task.goal, "가격")))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads)))
    assert report.review.action == "stop" and report.review.blocker is ReadCause.MODEL_STOPPED
    assert not reads and model.ainvoke.await_count == 1
    assert "private-" not in str(report)


@pytest.mark.parametrize("label", ["조회하지 않기", "재고"])
def test_question_is_waiting_and_answer_supersedes_wait(label):
    inquiry = Inquiry()

    async def scenario():
        report = await inquiry.start()
        assert report.review.action == "wait" and not report.review.targets
        pending = report.pending
        final = await pending.answer(inquiry.task, pending.run_id, choose(pending, label))
        assert inquiry.model.ainvoke.await_count == 1
        if label == "재고":
            assert final.review.action == "complete" and inquiry.reads == ["private-stock"]
            assert final.review.basis.run_id == report.review.basis.run_id
            assert final.review.basis.step_no > report.review.basis.step_no
        else:
            assert final.review.action == "stop" and final.review.blocker is ReadCause.CANCELLED
            assert final.review.basis == report.review.basis and not inquiry.reads

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "condition,expected,action",
    [("비가 오면", ReadCause.EXCLUDED, "complete"), ("맑으면", ReadCause.NO_MATCH, "replan")],
)
def test_not_applicable_and_no_matching_cafe_are_different(
    condition, expected, action, monkeypatch
):
    monkeypatch.setitem(demo._CAFES, "seoul", None)
    task = task_for(f"월요일 일정과 그 장소의 날씨를 확인하고 {condition} 근처 카페도 찾아줘")
    report = asyncio.run(demo._read_schedule(task))
    assert report.items[-1].cause is expected
    assert report.review.action == action
    assert report.review.targets == (("item-3",) if action == "replan" else ())
    if action == "replan":
        assert report.alternative.steps[0].ref == "item-3"
        assert report.result.status == TaskStatus.PARTIAL_FAILED
    else:
        assert report.alternative is None
    assert "면접" in report.result.message and "맑음" in report.result.message


def test_throttle_budget_is_not_reset_for_a_new_plan():
    task = task_for("가격 알려줘")
    data = catalog(task, [], outcome=ToolOutcome.FAILED)
    data["options"][0] = replace(data["options"][0], replan_on=(ReadCause.READ_FAILED,))

    def stop(event):
        if event.event_type == "tool_completed":
            trace.throttle_wait = float("inf")

    trace = RunTrace(task, stop)
    model = model_with(plan(part(task.goal, "가격")))
    report = asyncio.run(run_read_request(task, model, **data, trace=trace))
    assert report.review.blocker is ReadCause.LIMIT
    assert trace.tool_calls == trace.model_calls == 1
