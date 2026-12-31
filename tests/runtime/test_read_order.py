"""원 업무에서 확정한 순서, 자격과 선행 사실의 수명을 검사한다."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from app.contracts import Task, TaskStatus, ToolOutcome
from app.contracts.interfaces import StepSpec, ToolSpec
from app.core import gateway
from app.runtime.read_loop import ReadGoal, run_read_request
from app.runtime.read_plan import ReadCondition, ReadInput, ReadOption, ReadValue

from .run_helpers import call, model_with, new_scope


class Reads:
    def __init__(self, count=3):
        self.task = Task(task_id=uuid4(), scope=new_scope(), source="user", goal="조회 순서 대조")
        self.reads = []
        self.version = 1
        self.changes = None
        self.outcomes = {}
        self.events = []

        @tool(response_format="content_and_artifact")
        async def lookup(name: str):
            """지정한 공개 코드의 가상 자료를 반환한다."""
            self.reads.append(name)
            if name == self.changes:
                self.version += 1
            return f"private-{name}", self.outcomes.get(name, ToolOutcome.SUCCEEDED)

        self.tools = [ToolSpec(tool=lookup, needs_approval=False)]
        self.options = []
        for index in range(count):
            name = str(index)
            goal = ReadGoal(
                self.task,
                name,
                "lookup",
                {"name": name},
                lambda text, n=name: f"자료 {n}" if text == f"private-{n}" else None,
                field=name,
            )
            self.options.append(ReadOption(name, goal, lambda *_: "required", key=name))
        self.edit(0, revision=lambda: self.version)
        self.edit(1, after=("0",))

    def edit(self, index, **updates):
        self.options[index] = replace(self.options[index], **updates)

    def run(self, *, limit=20, choices=None, change_while_planning=False, on_event=None):
        if choices is None:
            choices = list(range(len(self.options), 0, -1))
        labels = [self.options[i - 1].description for i in choices]
        part = {"text": self.task.goal, "choices": labels, "remainder": "none"}
        reply = AIMessage(content="", tool_calls=[call("ReadPlan", parts=[part])])
        self.model = model_with(reply)
        if change_while_planning:

            async def changed(*args, **kwargs):
                self.version += 1
                return reply

            self.model.ainvoke.side_effect = changed
        return asyncio.run(
            run_read_request(
                self.task,
                self.model,
                tools=self.tools,
                options=self.options,
                coverage=lambda *_: "complete",
                max_model_calls=1,
                max_tool_calls=limit,
                on_event=on_event or self.events.append,
            )
        )


def test_revision_change_at_completion_hides_the_source_and_derived_values():
    case = Reads()

    def on_event(event):
        if event.event_type == "task_completed":
            case.version += 1

    report = case.run(on_event=on_event)
    assert case.version == 2
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [r.status for r in report.items] == ["met", "unknown", "unknown"]
    assert "자료 2" in report.result.message
    assert "자료 0" not in str(report) and "자료 1" not in str(report)


def test_change_while_planning_invalidates_only_that_branch():
    case = Reads()
    report = case.run(change_while_planning=True)
    assert case.reads == ["2"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [r.status for r in report.items] == ["met", "missing", "missing"]


def test_changed_source_blocks_publication_and_further_descendants():
    case = Reads(4)
    case.edit(2, after=("1",))
    case.changes = "1"
    report = case.run()
    assert case.reads == ["3", "0", "1"]
    assert [r.status for r in report.items] == ["met", "missing", "unknown", "unknown"]
    assert "자료 3" in report.result.message and "자료 0" not in report.result.message
    assert "자료 1" not in report.result.message


@pytest.mark.parametrize("change_at", ["plan", "action"])
def test_step_driver_stops_on_changed_parent_before_next_operation(change_at):
    case = Reads()

    @tool
    def browse(name: str):
        """가상 단계형 조회 도구."""
        raise AssertionError("단계형 조회만 허용")

    async def plan():
        if change_at == "plan":
            case.version += 1
        return "open"

    async def act():
        if change_at == "action":
            case.version += 1

    driver = Mock(
        model_calls=0,
        plan_one=AsyncMock(side_effect=plan),
        act_one=AsyncMock(side_effect=act),
        verify_one=Mock(return_value=False),
        finish=AsyncMock(return_value=("private", ToolOutcome.SUCCEEDED)),
        close=AsyncMock(),
    )
    stepper = StepSpec(create=lambda *_: driver, max_steps=3, timeout=5)
    case.tools.append(ToolSpec(tool=browse, needs_approval=False, stepper=stepper))
    case.edit(
        1,
        goal=replace(case.options[1].goal, tool="browse", answer=None, observe=lambda driver: None),
    )
    case.edit(2, after=("1",))
    report = case.run()
    assert driver.plan_one.await_count == 1
    assert driver.act_one.await_count == int(change_at == "action")
    driver.close.assert_awaited_once()
    assert case.reads == ["0"] and report.items[0].status == "missing"
    assert "private" not in report.result.message


@pytest.mark.parametrize(
    "invalid", ["self", "cycle", "unknown", "duplicate", "argument", "input-cycle"]
)
def test_malformed_registration_never_enters_gateway(invalid):
    case = Reads()
    if invalid == "duplicate":
        case.edit(2, key="1")
    elif invalid in ("argument", "input-cycle"):
        if invalid == "input-cycle":
            case.edit(0, goal=replace(case.options[0].goal, arguments={}))
        case.edit(0, inputs=(ReadInput("1", "name", ("x",)),))
    else:
        case.edit(0, after=({"self": "0", "cycle": "1", "unknown": "other"}[invalid],))
    with pytest.raises(ValueError):
        case.run()
    case.model.ainvoke.assert_not_awaited()
    assert not case.reads


def test_unselected_producer_does_not_enable_consumer():
    case = Reads()
    report = case.run(choices=[2, 3])
    assert case.reads == ["2"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [r.status for r in report.items] == ["missing", "met", "missing"]
    assert "선행" in report.items[0].message


def test_changed_field_does_not_hide_other_verified_field_of_same_lookup():
    case = Reads()
    case.edit(
        1,
        after=(),
        goal=replace(
            case.options[1].goal,
            arguments={"name": "0"},
            answer=lambda text: "별도 항목" if text == "private-0" else None,
        ),
    )
    case.edit(2, after=("1",))
    case.changes = "0"
    report = case.run()
    assert case.reads == ["0", "2"]
    assert [item.status for item in report.items] == ["met", "met", "unknown"]
    assert "별도 항목" in report.result.message and "자료 0" not in report.result.message


def test_same_lookup_with_incompatible_prerequisites_is_not_sent():
    case = Reads()
    case.edit(1, goal=replace(case.options[1].goal, arguments={"name": "0"}))
    report = case.run()
    assert report.result.status == TaskStatus.FAILED and not case.reads


def test_same_concrete_arguments_after_binding_do_not_repeat_a_read():
    case = Reads()
    case.edit(
        0,
        goal=replace(
            case.options[0].goal,
            answer=lambda text: ReadValue("코드 확인", "2") if text == "private-0" else None,
        ),
    )
    case.edit(
        1,
        inputs=(ReadInput("0", "name", ("2",)),),
        goal=replace(case.options[1].goal, arguments={}),
    )
    report = case.run()
    assert case.reads == ["2", "0"]
    assert [item.status for item in report.items] == ["met", "missing", "met"]
    assert report.items[1].cause == "duplicate"
    assert report.review.action == "stop" and not report.review.targets


def test_multiple_fields_share_call_and_only_validated_code_flows_to_next_tool():
    case = Reads()
    case.edit(
        1,
        after=(),
        goal=replace(
            case.options[1].goal,
            arguments={"name": "0"},
            answer=lambda text: ReadValue("표시", "next") if text == "private-0" else None,
        ),
    )
    case.edit(
        2,
        after=("0", "1"),
        inputs=(ReadInput("1", "name", ("next",)),),
        goal=replace(
            case.options[2].goal,
            arguments={},
            answer=lambda text: "확인" if text == "private-next" else None,
        ),
    )
    report = case.run(limit=2, choices=[3, 2, 2, 1])
    assert case.reads == ["0", "next"] and case.events[-1].tool_calls == 2
    assert report.result.status == TaskStatus.COMPLETED
    assert report.result.message == "확인\n표시\n자료 0"
    assert "private-" not in str(case.events) + str(case.model.ainvoke.await_args)


@pytest.mark.parametrize("limit", [5, 6])
def test_whole_plan_budget_and_single_gateway_turn(limit, monkeypatch):
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    case = Reads(6)
    for index in range(2, 6):
        case.edit(index, after=(str(index - 1),))
    report = case.run(limit=limit)
    assert invoke.await_count == case.events[-1].model_calls == 1
    if limit == 5:
        assert not case.reads and report.result.status == TaskStatus.FAILED
    else:
        assert case.reads == list("012345") and report.result.status == TaskStatus.COMPLETED
    assert case.events[-1].tool_calls == len(case.reads)


RAIN = ReadCondition("0", ("rain", "shower"), ("clear", "cloudy"))
DRY = ReadCondition("0", RAIN.false_codes, RAIN.true_codes)


def forecast(code, count=3):
    case = Reads(count)

    def weather(text):
        # 표시 문구만으로 분기를 허용하지 않는다.
        if code is None:
            return "rain"
        if text == "private-0":
            return ReadValue("날씨 확인", code)

    case.edit(0, goal=replace(case.options[0].goal, answer=weather))
    case.edit(1, after=(), when=RAIN)
    case.edit(2, when=DRY)
    return case


@pytest.mark.parametrize(
    "code,chosen,statuses",
    [
        ("rain", "1", ["excluded", "met", "met"]),
        ("shower", "1", ["excluded", "met", "met"]),
        ("clear", "2", ["met", "excluded", "met"]),
    ],
)
def test_only_matching_branch_runs_once_with_one_gateway_turn(code, chosen, statuses, monkeypatch):
    invoke = AsyncMock(wraps=gateway.invoke)
    monkeypatch.setattr(gateway, "invoke", invoke)
    case = forecast(code)
    report = case.run(choices=[3, 2, 2, 1])
    assert report.result.status == TaskStatus.COMPLETED
    assert [item.status for item in report.items] == statuses
    assert report.result.message.count("생략") == 1
    assert case.reads == ["0", chosen]
    assert invoke.await_count == case.events[-1].model_calls == 1
    assert case.events[-1].tool_calls == 2
    assert sum(e.event_type == "tool_started" for e in case.events) == 2
    visible = str(case.model.ainvoke.await_args) + str(case.events) + str(report)
    assert "shower" not in visible and "private-" not in visible


@pytest.mark.parametrize("code", [None, "unregistered", " rain "])
def test_unknown_condition_is_not_the_opposite_branch(code):
    case = forecast(code)
    report = case.run()
    assert case.reads == ["0"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items] == ["unknown", "unknown", "met"]
    assert "판별" in report.result.message and "생략" not in report.result.message


@pytest.mark.parametrize("outcome", [ToolOutcome.FAILED, ToolOutcome.PARTIAL, ToolOutcome.UNKNOWN])
def test_failed_condition_preserves_an_independent_read(outcome):
    case = forecast("clear", count=4)
    case.outcomes["0"] = outcome
    report = case.run()
    assert case.reads == ["3", "0"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items[:3]] == ["met", "missing", "missing"]
    assert report.items[3].status == ("failed" if outcome == ToolOutcome.FAILED else "unknown")
    assert "자료 3" in report.result.message and "생략" not in report.result.message


def test_false_condition_is_independent_of_another_prerequisite_failure():
    case = forecast("clear", count=4)
    case.edit(1, after=("3",))
    case.outcomes["3"] = ToolOutcome.FAILED
    report = case.run()
    assert case.reads == ["3", "0", "2"]
    assert [item.status for item in report.items] == ["failed", "met", "excluded", "met"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED


@pytest.mark.parametrize("limit,expected", [(2, []), (3, ["0", "1"])])
def test_conditional_plan_keeps_preflight_limit_and_counts_only_started_reads(limit, expected):
    case = forecast("rain")
    report = case.run(limit=limit)
    assert case.reads == expected
    assert case.events[-1].tool_calls == len(expected)
    assert case.events[-1].model_calls == 1
    assert report.result.status == (TaskStatus.COMPLETED if expected else TaskStatus.FAILED)


def test_omitted_source_cannot_authorize_either_branch():
    case = forecast("rain")
    report = case.run(choices=[2, 3])
    assert not case.reads
    assert report.result.status == TaskStatus.FAILED
    assert all(item.status == "missing" for item in report.items)


def test_exclusion_is_not_evidence_for_a_required_join():
    case = forecast("clear", count=4)
    case.edit(3, after=("1", "2"))
    report = case.run()
    assert case.reads == ["0", "2"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items] == ["missing", "met", "excluded", "met"]


def test_changed_source_revokes_selected_result_and_exclusion():
    case = forecast("rain", count=4)

    def revoke(event):
        if event.event_type == "task_completed":
            case.version += 1

    report = case.run(on_event=revoke)
    assert case.reads == ["3", "0", "1"]
    assert report.result.status == TaskStatus.PARTIAL_FAILED
    assert [item.status for item in report.items] == ["met", "missing", "unknown", "unknown"]
    assert "생략" not in report.result.message and "자료 1" not in report.result.message


@pytest.mark.parametrize(
    "condition",
    [
        ReadCondition("other", ("x",), ("y",)),
        ReadCondition("0", ("x",), ("y",)),
        ReadCondition("1", ("x",), ("y",)),
        ReadCondition("2", ("x",), ("x",)),
        ReadCondition("2", ("x",), ()),
        ReadCondition("2", ("",), ("y",)),
    ],
)
def test_invalid_condition_or_mixed_cycle_stops_before_model(condition):
    case = Reads()
    case.edit(0, when=condition)
    with pytest.raises(ValueError):
        case.run()
    case.model.ainvoke.assert_not_awaited()
    assert not case.reads


def test_conflicting_conditions_on_one_lookup_cannot_be_merged():
    case = forecast("rain")
    case.edit(2, goal=replace(case.options[2].goal, arguments={"name": "1"}))
    report = case.run()
    assert report.result.status == TaskStatus.FAILED
    assert not case.reads
