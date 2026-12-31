"""같은 조회 후보로 다른 요청을 처리하고 항목별 원 근거를 대조한다."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.contracts import Task, TaskStatus, ToolOutcome
from app.contracts.interfaces import ToolSpec
from app.core import gateway
from app.runtime.read_loop import ReadGoal, ReadOption, run_read_request
from app.runtime.read_plan import ReadPlan

from .run_helpers import model_with, new_scope


@pytest.fixture
def task():
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal="무게랑 가격 알려줘")


def part(text, *labels, remainder="none"):
    return {"text": text, "choices": list(labels), "remainder": remainder}


def plan(*parts, name="ReadPlan", identifier="proposal"):
    return AIMessage(
        content="private-전부 완료",
        tool_calls=[{"name": name, "id": identifier, "args": {"parts": list(parts)}}],
    )


def catalog(task, reads, *, outcome=ToolOutcome.SUCCEEDED):
    @tool(response_format="content_and_artifact")
    async def lookup(key: str):
        """가상 상품의 자료를 읽는다."""
        reads.append(key)
        data = {"가격": "3원", "무게": "2g"} if key == "private-product" else {"재고": "4개"}
        return json.dumps(data), outcome

    def option(label, alias, key="private-product"):
        def match(request, text):
            if request.constraints or "말고" in request.goal or "빼고" in request.goal:
                return "denied"
            if label in text:
                return "required"
            return "allowed" if alias in text else "denied"

        return ReadOption(
            description=label,
            goal=ReadGoal(
                task,
                f"private-{label}",
                "lookup",
                {"key": key},
                answer=lambda text: json.loads(text).get(label),
                field=label,
            ),
            match=match,
        )

    def coverage(request, labels):
        if "얼마" in request.goal and "얼마나" not in request.goal and "가격" not in labels:
            return "unclear"
        if "배송일" in request.goal:
            return "unsupported"
        return "complete"

    return {
        "coverage": coverage,
        "tools": [ToolSpec(tool=lookup, needs_approval=False)],
        "options": [
            option("가격", "얼마"),
            option("무게", "무겁"),
            option("재고", "남았", "private-stock"),
        ],
    }


def test_selects_independent_results_from_one_read(task, monkeypatch):
    events, reads = [], []
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    model = model_with(plan(part("무게랑 ", "무게", "무게"), part("가격 알려줘", "가격")))
    report = asyncio.run(
        run_read_request(
            task,
            model,
            **catalog(task, reads),
            on_event=events.append,
            max_model_calls=1,
            max_tool_calls=1,
        )
    )
    assert report.result.status == TaskStatus.COMPLETED
    assert report.result.message == "2g\n3원"
    assert [(g.ref, g.label, g.status) for g in report.items] == [
        ("item-1", "private-무게", "met"),
        ("item-2", "private-가격", "met"),
    ]
    assert reads == ["private-product"]
    assert invoke.await_count == model.ainvoke.await_count == 1
    (schema,) = invoke.await_args.kwargs["tools"].tools
    assert issubclass(schema, ReadPlan)
    assert schema.model_json_schema()["$defs"]["ReadPart"]["properties"]["choices"]["items"][
        "enum"
    ] == ["가격", "무게", "재고"]
    assert events[-1].model_calls == events[-1].tool_calls == 1
    sent = model.ainvoke.await_args.args[0]
    assert json.loads(sent[-1].text)["options"] == ["가격", "무게", "재고"]
    assert "private-" not in str(sent) + str(events) + report.result.message


@pytest.mark.parametrize(
    ("request_text", "choices", "answers", "keys"),
    [
        ("이거 얼마야?", ["가격"], ["3원"], ["private-product"]),
        (
            "남았어? 얼마나 무겁지?",
            ["재고", "무게"],
            ["4개", "2g"],
            ["private-stock", "private-product"],
        ),
    ],
)
def test_request_selects_a_subset_of_the_same_catalog(task, request_text, choices, answers, keys):
    reads = []
    task.goal = request_text
    model = model_with(plan(part(request_text, *choices)))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads)))
    assert report.result.status == TaskStatus.COMPLETED
    assert [g.message for g in report.items] == answers
    assert sorted(reads) == sorted(keys)


@pytest.mark.parametrize("text", ["무게랑 배송일 알려줘", "이거 얼마고 무게는?"])
def test_copied_request_cannot_hide_unanswered_clause(task, text):
    reads = []
    task.goal = text
    model = model_with(plan(part(task.goal, "무게")))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads)))
    if "배송일" in text:
        assert report.result.status == TaskStatus.PARTIAL_FAILED and reads == ["private-product"]
        assert "2g" in report.result.message and "지원하지 않는 요청" in report.result.message
    else:
        assert report.result.status == TaskStatus.FAILED and not reads
    assert any(item.status == "missing" for item in report.items)
    assert model.ainvoke.await_count == 1


def test_unselected_required_field_stays_missing_even_when_in_same_result(task):
    reads = []
    model = model_with(plan(part(task.goal, "무게")))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads)))
    assert reads == ["private-product"] and model.ainvoke.await_count == 1
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items] == ["met", "missing"]
    assert "2g" in report.result.message and "빠져" in report.result.message
    assert "3원" not in report.result.message


@pytest.mark.parametrize(
    "outcome,status",
    [
        (ToolOutcome.PARTIAL, "unknown"),
        (ToolOutcome.UNKNOWN, "unknown"),
        (ToolOutcome.FAILED, "failed"),
    ],
)
def test_never_infers_success_from_text_only(task, outcome, status):
    reads = []
    model = model_with(plan(part(task.goal, "가격", "무게")))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads, outcome=outcome)))
    assert report.result.status == TaskStatus.FAILED
    assert [item.status for item in report.items] == [status, status]
    assert "3원" not in report.result.message and "2g" not in report.result.message
    assert model.ainvoke.await_count == 1 and reads == ["private-product"]


def test_uses_separate_validators_and_partial_evidence(task):
    reads = []
    catalog_data = catalog(task, reads, outcome=ToolOutcome.PARTIAL)
    price, weight, _ = catalog_data["options"]

    def broken(text):
        raise ValueError("private-error")

    catalog_data["options"][:2] = [
        replace(price, goal=replace(price.goal, partial_answer=broken)),
        replace(weight, goal=replace(weight.goal, partial_answer=weight.goal.answer)),
    ]
    model = model_with(plan(part(task.goal, "무게", "가격")))
    report = asyncio.run(run_read_request(task, model, **catalog_data))
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [g.status for g in report.items] == ["met", "unknown"]
    assert report.items[0].message == "2g" and "검증" in report.items[1].message
    assert "private-error" not in report.result.message


@pytest.mark.parametrize(
    "proposal",
    [
        plan(part("무게랑 가격 알려줘", "무게", "가격"), identifier=" "),
        plan(part("무게랑 가격 알려줘", "무게", "가격"), name="lookup"),
        AIMessage(content="안녕", response_metadata={"stopReason": "max_tokens"}),
        RuntimeError("private-provider-body"),
    ],
)
def test_rejects_entire_unverifiable_plan_before_any_read(task, proposal):
    reads, events = [], []
    model = model_with(proposal, plan(part(task.goal, "가격", "무게")))
    report = asyncio.run(
        run_read_request(task, model, **catalog(task, reads), on_event=events.append)
    )
    assert report.result.status == TaskStatus.FAILED and not reads
    assert events[-1].tool_calls == 0 and events[-1].model_calls == model.ainvoke.await_count == 1
    assert "private-" not in report.result.message + str(events)


@pytest.mark.parametrize(
    "proposal",
    [
        plan(part("무게랑 ", "무게")),
        plan(part("가격 알려줘", "가격"), part("무게랑 ", "무게")),
        plan(part("무게랑 가격 알려줘", "무게", "재고")),
        plan(part("무게랑 ", "가격"), part("가격 알려줘", "무게")),
        plan(part("무게랑 가격 알려줘", "무게", True)),
        plan(part("무게랑 가격 알려줘", 0, 2)),
        plan(part("무게랑 가격 알려줘", "무게", "가격") | {"arguments": {"key": "private-stock"}}),
        AIMessage(content="private-전부 완료"),
    ],
)
def test_repair_once_via_same_gateway_without_replaying_the_proposal(task, proposal, monkeypatch):
    reads, events = [], []
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    model = model_with(proposal, plan(part(task.goal, "무게", "가격")))
    params = catalog(task, reads)
    params["options"].reverse()
    report = asyncio.run(run_read_request(task, model, **params, on_event=events.append))
    assert report.result.message == "2g\n3원"
    assert reads == ["private-product"]
    assert invoke.await_count == model.ainvoke.await_count == events[-1].model_calls == 2
    assert events[-1].tool_calls == 1
    assert [e.event_type for e in events if e.event_type.endswith("_started")] == [
        "task_started",
        "model_started",
        "model_started",
        "tool_started",
    ]
    sent = model.ainvoke.await_args.args[0]
    assert "이전 계획" in sent[0].text
    assert "private-" not in str(sent) + str(events) + report.result.message


@pytest.mark.parametrize("number", [0, 1, -1, 100, "2", False, "목록에 없는 이름"])
def test_wrong_choice_never_executes_by_position(task, number):
    reads = []
    invalid = plan(part(task.goal, number))
    model = model_with(invalid, invalid, plan(part(task.goal, "가격", "무게")))
    report = asyncio.run(run_read_request(task, model, **catalog(task, reads)))
    assert report.result.status == TaskStatus.WAITING_CLARIFICATION
    assert report.pending and not reads and model.ainvoke.await_count == 2


@pytest.mark.parametrize("case", ["limit", "unclear", "revoked", "cancelled"])
def test_repair_respects_scope_and_call_limits(task, case):
    reads, events = [], []
    params = catalog(task, reads)
    revision = 1
    params["options"][0] = replace(params["options"][0], revision=lambda: revision)
    bad = (
        plan(part(task.goal, remainder="unclear"))
        if case == "unclear"
        else plan(part(task.goal, 0))
    )
    model = model_with(bad, plan(part(task.goal, "가격", "무게")))

    def observe(event):
        nonlocal revision
        events.append(event)
        if case == "revoked" and event.event_type == "model_completed":
            revision += 1

    if case == "cancelled":
        from app.runtime.trace import RunTrace

        trace = RunTrace(task, observe)

        def change(event):
            observe(event)
            if event.event_type == "model_started" and event.call_index == 2:
                trace.stop_requested.set()

        trace.on_event = change
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run_read_request(task, model, **params, trace=trace))
    else:
        report = asyncio.run(
            run_read_request(
                task, model, **params, on_event=observe, max_model_calls=1 if case == "limit" else 3
            )
        )
        assert bool(report.pending) == (case != "revoked")
    assert not reads and model.ainvoke.await_count == 1


def test_unavailable_match_stops_repair_without_leaking_errors(task):
    reads = []
    data = catalog(task, reads)

    def check(request, text):
        nonlocal count
        count += 1
        if count > 1:
            raise RuntimeError("private-error")
        return "required"

    count = 0
    data["options"][0] = replace(data["options"][0], match=check)
    model = model_with(plan(part(task.goal, 0)))
    report = asyncio.run(run_read_request(task, model, **data))
    assert report.result.status == TaskStatus.FAILED and "private-" not in report.result.message
    assert not report.pending and model.ainvoke.await_count == 1 and not reads


@pytest.mark.parametrize("limit", ["exhausted", "insufficient", "wait", "warning"])
def test_repair_uses_followup_budget(task, limit):
    from app.contracts.agent_event import BudgetAlert
    from app.core.config import MAX_THROTTLE_WAIT
    from app.core.usage import today
    from app.runtime.trace import RunTrace

    reads = []

    def observe(event):
        if event.event_type == "model_completed":
            if limit == "wait":
                trace.throttle_wait = MAX_THROTTLE_WAIT
            else:
                trace.usage.add_alert(BudgetAlert(scope="user", status=limit), today())

    trace = RunTrace(task, observe)
    model = model_with(plan(part(task.goal, 0)), plan(part(task.goal, "무게", "가격")))
    report = asyncio.run(run_read_request(task, model, trace=trace, **catalog(task, reads)))
    if limit == "warning":
        assert report.result.status == TaskStatus.COMPLETED and reads == ["private-product"]
        assert trace.model_calls == model.ainvoke.await_count == 2
    else:
        assert report.pending and not reads
        assert trace.model_calls == model.ainvoke.await_count == 1


@pytest.mark.parametrize("case", ["negative", "constraint", "limit", "changed"])
def test_server_rechecks_scope_and_actual_batch_size(task, case):
    reads = []
    if case == "negative":
        task.goal = "무게 말고 가격만"
    elif case == "constraint":
        task.constraints = ["공개 문서만"]
    elif case == "limit":
        task.goal += " 재고도"
    params = catalog(task, reads)
    if case == "changed":
        original = params["options"][0]
        checks = iter(["required", "denied"])
        params["options"][0] = replace(original, match=lambda request, text: next(checks))
    choices = ["무게", "가격", "재고"] if case == "limit" else ["무게", "가격"]
    model = model_with(plan(part(task.goal, *choices)))
    report = asyncio.run(run_read_request(task, model, **params, max_tool_calls=1))
    assert report.result.status == TaskStatus.FAILED and not reads
    assert model.ainvoke.await_count == 1
    if case in ("changed", "limit"):
        assert [item.status for item in report.items] == ["missing"] * len(choices)
        assert ("바뀌어" if case == "changed" else "한도") in report.result.message


@pytest.mark.parametrize("case", ["owner", "approval", "duplicate", "argument"])
def test_registration_fails_before_model(task, case):
    reads = []
    params = catalog(task, reads)
    if case == "owner":
        task.scope = new_scope()
    elif case == "approval":
        params["tools"][0] = replace(params["tools"][0], needs_approval=True)
    elif case == "duplicate":
        params["options"].append(params["options"][0])
    else:
        params["options"][0].goal.arguments["private-input"] = 1
    model = model_with()
    with pytest.raises(ValueError):
        asyncio.run(run_read_request(task, model, **params))
    model.ainvoke.assert_not_awaited()
    assert not reads


def test_cancelled_plan_does_not_change_a_concurrent_request(task):
    async def scenario():
        entered = asyncio.Event()
        reads, events = [], []

        async def wait_for_plan(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        model = model_with()
        model.ainvoke.side_effect = wait_for_plan
        pending = asyncio.create_task(
            run_read_request(task, model, **catalog(task, reads), on_event=events.append)
        )
        try:
            await asyncio.wait_for(entered.wait(), 5)
            other = task.model_copy(
                update={"task_id": uuid4(), "scope": new_scope(), "goal": "재고"}
            )
            report = await run_read_request(
                other, model_with(plan(part(other.goal, "재고"))), **catalog(other, reads)
            )
            assert report.result.task_id == other.task_id and report.result.message == "4개"
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert events[-1].event_type == "task_cancelled" and reads == ["private-stock"]

    asyncio.run(scenario())
