"""새 조회 계획의 출처, 권한, 실제 도구 호출과 기존 결과 재사용을 한 실행에서 검사한다."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.tools import tool

from app.contracts import TaskStatus, ToolOutcome
from app.contracts.interfaces import StepSpec, ToolSpec
from app.core import gateway
from app.runtime.read_alternative import AlternativeRequest
from app.runtime.read_loop import Observation, run_read_request
from app.runtime.read_plan import ReadRoute, ReadValue
from app.runtime.read_review import ReadCause
from app.runtime.trace import RunTrace
from examples.read_trip import read_trip

from .run_helpers import model_with, new_scope
from .test_read_alternative import proposal
from .test_read_order import RAIN, Reads
from .test_read_request import catalog, part, plan
from .test_read_review import task_for


def test_trip_reuses_verified_city_and_schedule_then_resumes_transport(monkeypatch):
    task = task_for("교통편, 날씨, 일정, 목적지")
    reads, events = [], []
    model = model_with(
        plan(part(task.goal, "교통편", "날씨", "일정", "목적지")),
        proposal(("날씨", "다른 예보 조회")),
    )
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)

    async def fetch(key, place):
        reads.append((key, place))
        if key == "c":
            return "private-error", ToolOutcome.FAILED
        return {"a": "city=busan", "b": "화요일", "weather_backup": "흐림", "d": "기차"}[
            key
        ], ToolOutcome.SUCCEEDED

    report = asyncio.run(
        read_trip(
            task,
            model,
            fetch,
            weather_backup=lambda current: current == task,
            on_event=events.append,
        )
    )
    assert report.result.status == TaskStatus.COMPLETED
    assert report.result.message == "기차\n흐림\n화요일\n부산"
    assert report.review.action == "complete" and report.alternative is None
    assert report.revision.basis == report.review.basis
    assert report.revision.replaced == ("item-2",)
    assert report.revision.resumed == ("item-1",)
    assert report.revision.reused == ("item-3", "item-4")
    assert reads.count(("a", None)) == reads.count(("b", None)) == 1
    assert (
        reads.index(("c", "busan"))
        < reads.index(("weather_backup", "busan"))
        < reads.index(("d", None))
    )
    assert len(reads) == events[-1].tool_calls == 5
    assert model.ainvoke.await_count == invoke.await_count == events[-1].model_calls == 2
    assert len({e.run_id for e in events}) == 1 and events[-1].event_type == "task_completed"
    sent = str(model.ainvoke.await_args.args[0]) + str(events) + str(report.revision)
    for hidden in ("private-error", "busan", "weather_backup", "화요일"):
        assert hidden not in sent


def test_lost_observation_while_planning_invalidates_the_dependent_backup():
    case = Reads(count=2)
    valid = True

    @tool
    def observe_source(name: str):
        """단계형 조회가 확인한 원 자료."""
        raise AssertionError("단계형 조회만 허용")

    driver = Mock(
        model_calls=0,
        plan_one=AsyncMock(return_value="open"),
        act_one=AsyncMock(),
        verify_one=Mock(return_value=False),
        finish=AsyncMock(return_value=("source", ToolOutcome.SUCCEEDED)),
        close=AsyncMock(),
    )
    stepper = StepSpec(create=lambda *_: driver, max_steps=3, timeout=5)
    case.tools.append(ToolSpec(tool=observe_source, needs_approval=False, stepper=stepper))
    case.edit(
        0,
        goal=replace(
            case.options[0].goal,
            tool="observe_source",
            answer=None,
            observe=lambda _: Observation(
                current=lambda: valid,
                answer=lambda text: "원 조회" if text == "source" else None,
            ),
        ),
    )
    case.outcomes["1"] = ToolOutcome.FAILED
    case.edit(
        1,
        replan_on=(ReadCause.READ_FAILED,),
        alternative_methods=(ReadRoute("대체 조회", "lookup", {"name": "new"}, lambda _: True),),
    )
    model = model_with(plan(part(case.task.goal, "0", "1")), proposal(("1", "대체 조회")))

    def invalidate(event):
        nonlocal valid
        if event.event_type == "model_completed" and event.call_index == 2:
            valid = False

    report = asyncio.run(
        run_read_request(
            case.task,
            model,
            options=case.options,
            tools=case.tools,
            coverage=lambda *_: "complete",
            on_event=invalidate,
        )
    )
    assert model.ainvoke.await_count == 2 and not valid
    assert case.reads == ["1"] and report.result.status == TaskStatus.FAILED
    assert [item.cause for item in report.items] == [ReadCause.STALE, ReadCause.STALE]
    assert report.revision is None and report.alternative is None
    assert "원 조회" not in report.result.message


@pytest.mark.parametrize("code,expected", [("clear", "excluded"), ("rain", "missing")])
def test_recovered_condition_is_checked_even_if_another_parent_failed(code, expected):
    case = Reads()
    case.outcomes = {"0": ToolOutcome.FAILED, "2": ToolOutcome.FAILED}
    case.edit(
        0,
        goal=replace(case.options[0].goal, answer=lambda _: ReadValue("예보", code)),
        replan_on=(ReadCause.READ_FAILED,),
        alternative_methods=(ReadRoute("다른 예보", "lookup", {"name": "new"}, lambda _: True),),
    )
    case.edit(1, after=("2",), when=RAIN)
    model = model_with(plan(part(case.task.goal, "0", "1", "2")), proposal(("0", "다른 예보")))
    report = asyncio.run(
        run_read_request(
            case.task, model, options=case.options, tools=case.tools, coverage=lambda *_: "complete"
        )
    )
    assert [item.status for item in report.items] == ["met", expected, "failed"]
    assert case.reads == ["0", "2", "new"] and not report.revision.resumed


@pytest.mark.parametrize("same_field", [True, False])
def test_combined_backup_requires_distinct_verified_fields(same_field):
    case = Reads(count=2)
    case.outcomes = {"0": ToolOutcome.FAILED, "1": ToolOutcome.FAILED}
    for index in range(2):
        case.edit(
            index,
            after=(),
            goal=replace(
                case.options[index].goal,
                field="result" if same_field else str(index),
                answer=lambda text, i=index: f"값 {i}" if text == "private-new" else None,
            ),
            replan_on=(ReadCause.READ_FAILED,),
            alternative_methods=(
                ReadRoute("공통 목록", "lookup", {"name": "new"}, lambda _: True),
            ),
        )
    model = model_with(
        plan(part(case.task.goal, "0", "1")), proposal(("0", "공통 목록"), ("1", "공통 목록"))
    )
    report = asyncio.run(
        run_read_request(
            case.task, model, options=case.options, tools=case.tools, coverage=lambda *_: "complete"
        )
    )
    if same_field:
        assert case.reads == ["0", "1"] and report.revision is None
        assert report.result.status == TaskStatus.FAILED
    else:
        assert case.reads == ["0", "1", "new"]
        assert report.result.message == "값 0\n값 1"


@pytest.mark.parametrize("mode", ["budget", "unknown"])
def test_whole_backup_batch_checks_remaining_capacity_and_stops_on_unknown(mode):
    case = Reads(count=2)
    case.outcomes = {"0": ToolOutcome.FAILED, "1": ToolOutcome.FAILED, "new0": ToolOutcome.UNKNOWN}
    for index in range(2):
        case.edit(
            index,
            after=(),
            replan_on=(ReadCause.READ_FAILED,),
            alternative_methods=(
                ReadRoute("대체 조회", "lookup", {"name": f"new{index}"}, lambda _: True),
            ),
        )
    model = model_with(
        plan(part(case.task.goal, "0", "1")), proposal(("1", "대체 조회"), ("0", "대체 조회"))
    )
    report = asyncio.run(
        run_read_request(
            case.task,
            model,
            options=case.options,
            tools=case.tools,
            coverage=lambda *_: "complete",
            max_tool_calls=3 if mode == "budget" else 4,
        )
    )
    assert model.ainvoke.await_count == 2 and report.result.status == TaskStatus.FAILED
    if mode == "budget":
        assert case.reads == ["0", "1"] and report.review.blocker is ReadCause.LIMIT
    else:
        assert case.reads == ["0", "1", "new0"]
        assert report.review.action == "verify" and report.review.targets == ("item-1",)


class Product:
    def __init__(self, *, weight=True):
        names = ["가격", "무게"] if weight else ["가격"]
        self.task = task_for("과 ".join(names) + " 알려줘")
        self.events, self.reads = [], []
        self.allowed = True
        self.version = self.weight_version = 1
        self.outcome = ToolOutcome.SUCCEEDED
        self.model = model_with(
            plan(part(self.task.goal, *names)), proposal(("가격", "공식 가격표"))
        )

        @tool(response_format="content_and_artifact")
        async def lookup(key: str, page: int = 1):
            """가상 상품의 허용된 출처를 조회한다."""
            self.reads.append((key, page))
            if key == "private-product":
                return json.dumps({"무게": "2g"}), ToolOutcome.SUCCEEDED
            return json.dumps({"무게": "무관한 값", "가격": "3원"}), self.outcome

        self.data = catalog(self.task, self.reads)
        self.data["tools"] = [ToolSpec(tool=lookup, needs_approval=False)]
        price, mass, _ = self.data["options"]
        self.route = ReadRoute(
            "공식 가격표",
            "lookup",
            {"key": "private-backup"},
            lambda request: request == self.task and self.allowed,
        )
        self.data["options"] = [
            replace(
                price,
                replan_on=(ReadCause.INSUFFICIENT_EVIDENCE,),
                alternative_methods=(self.route,),
                revision=lambda: self.version,
            ),
            replace(mass, revision=lambda: self.weight_version),
        ]

    def run(self, change=None, **limits):
        def observe(event):
            self.events.append(event)
            if change:
                change(event)

        return asyncio.run(
            run_read_request(
                self.task, self.model, **self.data, on_event=observe, max_model_calls=2, **limits
            )
        )


@pytest.mark.parametrize("weight", [True, False])
def test_replace_only_price_even_when_original_read_shared_or_entirely_failed(weight):
    case = Product(weight=weight)
    report = case.run(max_tool_calls=2)
    assert report.result.status == TaskStatus.COMPLETED
    assert report.result.message == ("3원\n2g" if weight else "3원")
    assert report.revision.reused == (("item-2",) if weight else ())
    assert report.revision.replaced == ("item-1",)
    assert case.reads == [("private-product", 1), ("private-backup", 1)]
    assert case.events[-1].event_type == "task_completed"
    assert case.events[-1].model_calls == case.events[-1].tool_calls == 2


@pytest.mark.parametrize(
    "signal", ["denied", "revoked", "version", "stale_weight", "stale_price", "late"]
)
def test_only_current_facts_survive_scope_and_version_changes(signal):
    case = Product()
    case.allowed = signal != "denied"

    def change(event):
        if event.event_type == "model_completed" and event.call_index == 2:
            if signal == "revoked":
                case.allowed = False
            if signal == "version":
                case.version += 1
        if event.event_type == "tool_completed" and event.call_index == 2:
            if signal == "stale_weight":
                case.weight_version += 1
            if signal == "stale_price":
                case.version += 1
        if event.event_type == "task_completed" and signal == "late":
            case.allowed = False

    report = case.run(change)
    assert case.model.ainvoke.await_count == (1 if signal == "denied" else 2)
    assert len(case.reads) == (1 if signal in ("denied", "revoked", "version") else 2)
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert ("2g" in report.result.message) == (signal != "stale_weight")
    assert ("3원" in report.result.message) == (signal == "stale_weight")
    assert report.review.action == "stop" and report.alternative is None
    if signal == "stale_weight":
        assert not report.revision.reused


@pytest.mark.parametrize(
    "case_name", ["same", "default", "wrong_run", "generation", "duplicate", "limit"]
)
def test_invalid_or_replayed_revision_cannot_start_a_read(monkeypatch, case_name):
    case = Product()
    if case_name in ("same", "default"):
        case.route.arguments["key"] = "private-product"
        if case_name == "default":
            case.route.arguments["page"] = 1
    elif case_name != "limit":
        original = AlternativeRequest.resolve

        def changed(request, args):
            result = original(request, args)
            if case_name == "duplicate":
                return replace(result, steps=result.steps * 2)
            basis = result.basis
            basis = (
                replace(basis, run_id="other")
                if case_name == "wrong_run"
                else replace(basis, generation=basis.generation + 1)
            )
            return replace(result, basis=basis)

        monkeypatch.setattr(AlternativeRequest, "resolve", changed)
    report = case.run(max_tool_calls=1 if case_name == "limit" else 2)
    assert report.revision is None and report.alternative is None
    assert report.review.action == "stop" and report.result.status == TaskStatus.PARTIAL_FAILED
    assert case.reads == [("private-product", 1)] and "2g" in report.result.message
    # 다른 이름과 명시한 기본값만 남았다면 대안을 고르는 호출도 필요 없다.
    assert case.model.ainvoke.await_count == (1 if case_name in ("same", "default", "limit") else 2)


@pytest.mark.parametrize(
    "outcome,action", [(ToolOutcome.FAILED, "stop"), (ToolOutcome.UNKNOWN, "verify")]
)
def test_unresolved_backup_cannot_launch_another_model_turn(outcome, action):
    case = Product()
    case.outcome = outcome
    report = case.run()
    assert report.review.action == action and report.result.status == TaskStatus.PARTIAL_FAILED
    assert len(case.reads) == case.model.ainvoke.await_count == 2
    assert "2g" in report.result.message and "3원" not in report.result.message


@pytest.mark.parametrize("mutation", ["run", "suspended", "owner", "constraint"])
def test_invalid_execution_discards_a_late_response(mutation):
    case = Product(weight=False)

    def change(event):
        if event.event_type == "tool_completed" and event.call_index == 2:
            if mutation == "run":
                trace.run_id = task_for("다른 실행").task_id
            elif mutation == "suspended":
                trace.suspended = True
            elif mutation == "owner":
                trace.task.scope = new_scope()
            else:
                trace.task.constraints.append("조회 중지")

    trace = RunTrace(case.task, change)
    report = asyncio.run(run_read_request(case.task, case.model, trace=trace, **case.data))
    assert trace.tool_calls == 2 and report.result.status == TaskStatus.FAILED
    assert report.revision is None and report.review.action == "stop"
    assert "3원" not in report.result.message


def test_cancellation_of_injected_trace_discards_the_late_response():
    case = Product()

    def stop(event):
        case.events.append(event)
        if event.event_type == "tool_completed" and event.call_index == 2:
            trace.stop_requested.set()

    trace = RunTrace(case.task, stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_read_request(case.task, case.model, trace=trace, **case.data))
    assert trace.tool_calls == trace.model_calls == 2
    assert case.events[-1].event_type == "tool_completed"
