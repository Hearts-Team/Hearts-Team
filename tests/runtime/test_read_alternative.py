"""대안은 같은 실행에서 한 번 제안하며 조회 결과와 실행 권한을 만들지 않는다."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from app.contracts import TaskStatus, ToolOutcome
from app.contracts.agent_event import BudgetAlert
from app.core import gateway
from app.core.config import MAX_THROTTLE_WAIT
from app.core.usage import today
from app.runtime.read_alternative import AlternativePlan, AlternativeStep
from app.runtime.read_loop import run_read_request
from app.runtime.read_review import NoMatch, ReadCause
from app.runtime.trace import RunTrace

from .run_helpers import model_with
from .test_read_choice import choose
from .test_read_request import catalog, part, plan
from .test_read_review import task_for


def proposal(*choices, identifier="alternative", name="AlternativePlan", **extra):
    args = {"choices": [{"goal": g, "method": m} for g, m in choices], **extra}
    return AIMessage(
        content="private-모든 목표 달성",
        tool_calls=[{"name": name, "args": args, "id": identifier}],
    )


def price_data(task, reads, *, outcome=ToolOutcome.SUCCEEDED):
    data = catalog(task, reads, outcome=outcome)
    price = data["options"][0]
    data["options"][0] = replace(
        price,
        goal=replace(price.goal, answer=lambda _: NoMatch()),
        replan_on=(ReadCause.NO_MATCH, ReadCause.READ_FAILED, ReadCause.INSUFFICIENT_EVIDENCE),
        alternative_methods=("공식 가격표", "매장 가격표"),
    )
    return data


def test_only_unmet_public_fields_go_to_gateway_before_the_one_terminal_event(monkeypatch):
    task = task_for("가격과 무게 알려줘")
    reads, events = [], []
    data = price_data(task, reads)
    initial = plan(part(task.goal, "무게", "가격"))
    alternative = proposal(("가격", "매장 가격표"))
    for reply in (initial, alternative):
        reply.usage_metadata = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    model = model_with(initial, alternative)
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    report = asyncio.run(
        run_read_request(task, model, **data, on_event=events.append, max_model_calls=2)
    )
    assert report.alternative.steps == (AlternativeStep("item-2", "매장 가격표"),)
    assert report.alternative.basis == report.review.basis
    assert report.review.basis.run_id == str(events[-1].run_id)
    assert report.review.action == "replan"
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert "2g" in report.result.message and "매장 가격표" not in report.result.message
    assert reads == ["private-product"]
    assert invoke.await_count == model.ainvoke.await_count == events[-1].model_calls == 2
    assert events[-1].tool_calls == 1
    assert (events[-1].input_tokens, events[-1].output_tokens) == (20, 4)
    assert [e.event_type for e in events if e.event_type.startswith("task_")] == [
        "task_started",
        "task_completed",
    ]
    assert events[-2].event_type == "model_completed"
    (schema,) = invoke.await_args.kwargs["tools"].tools
    assert issubclass(schema, AlternativePlan)
    sent = model.ainvoke.await_args.args[0]
    assert len(sent) == 2
    assert json.loads(sent[-1].text) == {
        "targets": [
            {"goal": "가격", "cause": "no_match", "methods": ["공식 가격표", "매장 가격표"]}
        ]
    }
    outbound = str(sent) + str(schema.model_json_schema())
    for hidden in ("무게", "재고", "item-2", "2g", "3원", str(events[-1].run_id), "private-"):
        assert hidden not in outbound
    assert "private-" not in str(events) + report.result.message + str(report.alternative)


@pytest.mark.parametrize(
    "methods,causes",
    [
        (("다른 가격표",), ()),
        ((" ",), (ReadCause.NO_MATCH,)),
        (("목록", "목록"), (ReadCause.NO_MATCH,)),
        (("가격",), (ReadCause.NO_MATCH,)),
    ],
)
def test_bad_method_registrations_fail_before_gateway(methods, causes):
    task = task_for("가격 알려줘")
    data = price_data(task, [])
    data["options"][0] = replace(data["options"][0], replan_on=causes, alternative_methods=methods)
    model = model_with()
    with pytest.raises(ValueError, match="공개 방법"):
        asyncio.run(run_read_request(task, model, **data))
    model.ainvoke.assert_not_awaited()


@pytest.mark.parametrize("case", ["reverse", "partial", "swapped", "omitted"])
def test_batch_must_cover_every_target_with_its_own_method_or_null(case):
    outcome = ToolOutcome.PARTIAL if case == "partial" else ToolOutcome.FAILED
    task = task_for("무게와 가격 알려줘")
    reads = []
    data = price_data(task, reads, outcome=outcome)
    weight = data["options"][1]
    data["options"][1] = replace(
        weight, replan_on=data["options"][0].replan_on, alternative_methods=("상품 사양표",)
    )
    reply = {
        "reverse": proposal(("가격", "공식 가격표"), ("무게", "상품 사양표")),
        "partial": proposal(("가격", None), ("무게", "상품 사양표")),
        "swapped": proposal(("가격", "상품 사양표"), ("무게", "공식 가격표")),
        "omitted": proposal(("가격", "공식 가격표")),
    }[case]
    model = model_with(plan(part(task.goal, "무게", "가격")), reply)
    report = asyncio.run(run_read_request(task, model, **data))
    if case in ("swapped", "omitted"):
        assert report.alternative is None and report.review.blocker is ReadCause.INVALID_PLAN
    else:
        expected = [AlternativeStep("item-1", "상품 사양표")]
        if case == "reverse":
            expected.append(AlternativeStep("item-2", "공식 가격표"))
        assert report.alternative.steps == tuple(expected)
    assert report.result.status == TaskStatus.FAILED
    assert model.ainvoke.await_count == 2 and reads == ["private-product"]


@pytest.mark.parametrize(
    "reply",
    [
        RuntimeError("private-provider"),
        AIMessage(content="private-완료"),
        proposal(("가격", "공식 가격표"), name="lookup"),
        proposal(("가격", "공식 가격표"), identifier="proposal"),
        proposal(("가격", "공식 가격표"), identifier=" "),
        proposal(("가격", "공식 가격표"), arguments={"key": "private-input"}),
        proposal(("가격", "공식 가격표"), ("가격", "매장 가격표")),
        proposal(("무게", "공식 가격표")),
        proposal(("가격", "상품 사양표")),
        proposal(("가격", None)),
        proposal(("가격", "공식 가격표")).model_copy(
            update={"response_metadata": {"status": "incomplete"}}
        ),
    ],
)
def test_unusable_proposal_does_not_repair_repeat_or_erase_independent_success(reply):
    task = task_for("가격과 무게 알려줘")
    reads = []
    model = model_with(plan(part(task.goal, "가격", "무게")), reply)
    report = asyncio.run(run_read_request(task, model, **price_data(task, reads)))
    assert report.alternative is None and report.review.action == "stop"
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert "2g" in report.result.message and "private-" not in report.result.message
    assert model.ainvoke.await_count == 2 and reads == ["private-product"]


@pytest.mark.parametrize("when", ["before", "started", "received", "terminal", "revoked", "wait"])
def test_changed_evidence_or_scope_cannot_produce_a_late_plan(when):
    task = task_for("가격과 무게 알려줘")
    reads = []
    data = price_data(task, reads)
    revision, allowed = 1, True
    data["options"][0] = replace(
        data["options"][0],
        revision=lambda: revision,
        match=lambda *_: "required" if allowed else "denied",
    )

    def update(event):
        nonlocal revision, allowed
        if event.event_type == "tool_completed" and when == "before":
            revision += 1
        if event.event_type == "model_started" and event.call_index == 2:
            if when == "started":
                revision += 1
            if when == "wait":
                trace.throttle_wait = MAX_THROTTLE_WAIT
        if event.event_type == "model_completed" and event.call_index == 2:
            if when == "received":
                revision += 1
            if when == "revoked":
                allowed = False
        if event.event_type == "task_completed" and when == "terminal":
            revision += 1

    model = model_with(plan(part(task.goal, "가격", "무게")), proposal(("가격", "공식 가격표")))
    trace = RunTrace(task, update) if when == "wait" else None
    report = asyncio.run(
        run_read_request(
            task, model, **data, trace=trace, on_event=update if trace is None else None
        )
    )
    assert report.alternative is None and report.review.action == "stop"
    assert model.ainvoke.await_count == (1 if when in ("before", "started", "wait") else 2)
    assert ("2g" in report.result.message) == (when != "revoked")


@pytest.mark.parametrize("reason", ["model", "tool", "unknown", "not_registered"])
def test_no_call_for_unknown_ineligible_or_exhausted_request(reason):
    task = task_for("가격 알려줘")
    data = price_data(
        task, [], outcome=ToolOutcome.UNKNOWN if reason == "unknown" else ToolOutcome.FAILED
    )
    if reason == "not_registered":
        data["options"][0] = replace(data["options"][0], alternative_methods=())
    model = model_with(plan(part(task.goal, "가격")))
    report = asyncio.run(
        run_read_request(
            task,
            model,
            **data,
            max_model_calls=1 if reason == "model" else 2,
            max_tool_calls=1 if reason == "tool" else 2,
        )
    )
    assert model.ainvoke.await_count == 1 and report.alternative is None
    assert report.review.action == {"unknown": "verify", "not_registered": "replan"}.get(
        reason, "stop"
    )


@pytest.mark.parametrize("when", ["tool_completed", "model_completed"])
def test_unselected_stock_revision_does_not_invalidate_a_price_proposal(when):
    task = task_for("가격 알려줘")
    reads = []
    data = price_data(task, reads)
    revision = 1
    data["options"][2] = replace(data["options"][2], revision=lambda: revision)

    def change(event):
        nonlocal revision
        if event.event_type == when and (when == "tool_completed" or event.call_index == 2):
            revision += 1

    model = model_with(plan(part(task.goal, "가격")), proposal(("가격", "공식 가격표")))
    report = asyncio.run(run_read_request(task, model, **data, on_event=change))
    assert revision == 2 and reads == ["private-product"]
    assert report.review.action == "replan"
    assert report.alternative.steps == (AlternativeStep("item-1", "공식 가격표"),)
    assert model.ainvoke.await_count == 2


def test_parent_revision_withdraws_a_late_alternative_for_its_child():
    task = task_for("가격과 재고 알려줘")
    reads, events = [], []
    data = catalog(task, reads)
    price, _, stock = data["options"]
    revision = 1
    data["options"] = [
        replace(price, key="price", revision=lambda: revision),
        replace(
            stock,
            after=("price",),
            goal=replace(stock.goal, answer=lambda _: NoMatch()),
            replan_on=(ReadCause.NO_MATCH,),
            alternative_methods=("창고 목록",),
        ),
    ]

    def change(event):
        nonlocal revision
        events.append(event)
        if event.event_type == "model_completed" and event.call_index == 2:
            revision += 1

    model = model_with(plan(part(task.goal, "가격", "재고")), proposal(("재고", "창고 목록")))
    report = asyncio.run(run_read_request(task, model, **data, on_event=change))
    assert revision == 2 and reads == ["private-product", "private-stock"]
    assert report.alternative is None and report.review.action == "stop"
    assert all(item.cause is ReadCause.STALE for item in report.items)
    assert report.result.status == TaskStatus.FAILED
    assert events[-1].event_type == "task_failed" and "3원" not in events[-1].failure


@pytest.mark.parametrize(
    "signal", ["model_started", "model_completed", "warning", "insufficient", "exhausted"]
)
def test_same_run_budget_and_cancellation_at_the_alternative_boundary(signal):
    task = task_for("가격 알려줘")
    reads, events = [], []

    def observe(event):
        events.append(event)
        if event.call_index != 2:
            return
        if event.event_type == signal:
            trace.stop_requested.set()
        elif event.event_type == "model_started" and not signal.startswith("model_"):
            trace.usage.add_alert(BudgetAlert(scope="user", status=signal), today())

    trace = RunTrace(task, observe)
    model = model_with(plan(part(task.goal, "가격")), proposal(("가격", "공식 가격표")))
    run = run_read_request(task, model, trace=trace, **price_data(task, reads))
    if signal.startswith("model_"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
    else:
        report = asyncio.run(run)
        if signal == "warning":
            assert report.alternative is not None
        else:
            assert report.alternative is None and report.review.blocker is ReadCause.LIMIT
    assert reads == ["private-product"] and trace.model_calls == 2
    assert model.ainvoke.await_count == (2 if signal in ("model_completed", "warning") else 1)
    assert not any(
        e.event_type in ("task_completed", "task_failed", "task_cancelled") for e in events
    )


def test_one_confirmed_question_produces_at_most_one_proposal():
    task = task_for("상품 알려줘")
    reads, events = [], []
    data = price_data(task, reads)
    data["options"] = [replace(data["options"][0], match=lambda *_: "ask")]
    model = model_with(plan(part(task.goal, "가격")), proposal(("가격", "공식 가격표")))

    async def scenario():
        first = await run_read_request(
            task, model, **data, on_event=events.append, max_model_calls=2
        )
        assert first.review.action == "wait" and not first.alternative
        pending = first.pending
        answer = choose(pending, "가격")
        results = await asyncio.gather(
            *(pending.answer(task, pending.run_id, answer) for _ in range(2)),
            return_exceptions=True,
        )
        assert sum(isinstance(r, ValueError) for r in results) == 1
        report = next(r for r in results if not isinstance(r, Exception))
        assert report.alternative.steps == (AlternativeStep("item-1", "공식 가격표"),)
        assert report.alternative.basis.run_id == str(pending.run_id)

    asyncio.run(scenario())
    assert reads == ["private-product"] and model.ainvoke.await_count == 2
    assert events[-1].model_calls == 2 and events[-1].tool_calls == 1
