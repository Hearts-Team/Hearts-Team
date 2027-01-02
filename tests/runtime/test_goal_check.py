"""목표 대조 지침과 기존 재계획·중단·정산 경계를 확인한다."""

import asyncio
from uuid import uuid4

import pytest

from app.contracts import ClarificationAnswer, Task
from app.core.config import ModelRole, ModelRoutes
from app.runtime import AgentRuntime, checkpoint, planner
from app.runtime.demo import schedule_tool
from app.runtime.routing import should_check_goal
from app.runtime.trace import RunTrace
from tools.runtime_benchmark import goals

from .openai_helpers import call as sdk_call
from .openai_helpers import message, response
from .run_helpers import call, new_scope, question, script
from .test_task_progress import lookup, old_index, plan, reader, step


def task(goal):
    return Task(task_id=uuid4(), scope=new_scope(), source="user", goal=goal)


def agent(model, spec, **options):
    return AgentRuntime(
        model,
        tools=[spec],
        routes=ModelRoutes.load("openai", llm_gateway="terra"),
        goal_check=True,
        **options,
    )


def test_synthesis_requires_more_than_retries_or_approval():
    routes = ModelRoutes.load("openai", llm_gateway="auto")
    role = ModelRole.SYNTHESIZE
    goal = "오늘 일정 알려줘"
    assert not should_check_goal(routes, role, goal, {"tool_calls": 3, "plan_repairs": 1})
    assert not should_check_goal(routes, role, "두 곳 비교해", {"requested": ["pay"]})
    assert not should_check_goal(
        routes, role, "두 곳 비교해", {"attempts": [{"outcome": "unknown"}]}
    )
    assert should_check_goal(
        routes, role, "경로를 찾아 줘", {"plan": [{"after": []}, {"after": [1]}]}
    )
    assert not should_check_goal(ModelRoutes.load("mock"), ModelRole.AGENT, "두 곳 비교해", {})


def test_only_explicit_correction_reuses_complexity_of_linked_user_request():
    routes = ModelRoutes.load("openai", llm_gateway="terra")
    goal = "예산만 1만5천원으로 바꿔 줘"
    state = {"recent_messages": [{"role": "user", "text": "두 상품을 비교해 줘"}]}
    assert should_check_goal(routes, ModelRole.AGENT, goal, state)
    assert not should_check_goal(routes, ModelRole.AGENT, "오늘 일정 알려 줘", state)
    assert not should_check_goal(routes, ModelRole.AGENT, goal, {})
    state["recent_messages"][0]["role"] = "assistant"
    assert not should_check_goal(routes, ModelRole.AGENT, goal, state)


@pytest.mark.parametrize("decision", [True, False])
def test_add_missing_read_without_repeating_success(decision):
    seen = []
    first = step("월요일 확인", "get_schedule")
    second = step("화요일 확인", "get_schedule")
    model = script(
        plan(first),
        [call("get_schedule", "mon", day="월요일")],
        plan(first, second, ident="extend"),
        [call("get_schedule", "tue", day="화요일")],
        "두 일정을 확인했습니다.",
    )
    request = task("월요일과 화요일 일정을 비교해 줘")
    trace = RunTrace(request, None)
    calendar = schedule_tool(lambda day, result: seen.append(day))
    runtime = agent(model, reader(calendar), decision_7c=decision)
    result = asyncio.run(runtime.run(request, trace=trace))
    assert result.status == "completed"
    assert seen == ["월요일", "화요일"] and trace.tool_calls == 2
    assert trace.model_calls == 5
    turns = [c.args[0] for c in model.ainvoke.await_args_list]
    assert all(m[0].text.count(planner.GOAL_CHECK) == 1 for m in turns)
    assert planner.EXTEND_PLAN in turns[2][0].text
    assert "1 succeeded" in turns[3][0].text
    assert "2 succeeded" in turns[-1][0].text
    assert [m.tool_call_id for m in turns[-1] if m.name == "get_schedule" and m.type == "tool"] == [
        "mon",
        "tue",
    ]


def test_final_slot_does_not_offer_another_read_or_accept_failed_goal():
    request = task("두 자료의 장단점을 분석해 줘")
    model = script(plan(step("자료 확인", "old_index")), [call("old_index")], "전체 완료")
    trace = RunTrace(request, None)
    runtime = agent(model, reader(old_index), max_model_calls=3, decision_7c=True)
    result = asyncio.run(runtime.run(request, trace=trace))
    prompt = model.ainvoke.await_args_list[-1].args[0][0].text
    one_read = model.ainvoke.await_args_list[1].args[0][0].text
    assert planner.SUPPLEMENT in one_read and planner.EXTEND_PLAN not in one_read
    assert planner.GOAL_CHECK in prompt and planner.SUPPLEMENT not in prompt
    assert "추가 조회 없이" in prompt
    assert trace.model_calls == 3 and trace.tool_calls == 1
    assert result.status == "partial_failed" and "실패" in result.message


@pytest.mark.parametrize("limits", [{"max_model_calls": 4}, {"max_tool_calls": 3}])
def test_last_read_after_failure_does_not_suggest_replanning(limits):
    request = task("두 자료를 비교해 줘")
    model = script(
        plan(step("자료 확인", "old_index")),
        [call("old_index")],
        "미확인",
        "미확인",
        "미확인",
    )
    result = asyncio.run(agent(model, reader(old_index), decision_7c=True, **limits).run(request))
    prompt = model.ainvoke.await_args_list[2].args[0][0].text
    assert "계획 수정 없이" in prompt
    assert "plan_task로 미완료 단계만 수정" not in prompt
    assert planner.EXTEND_PLAN not in prompt
    assert result.status == "partial_failed"


def test_resume_keeps_correction_and_original_goal_without_saving_the_rule():
    async def scenario():
        request = task("무료배송 상품을 2만원 이하로 비교해 줘")
        trace = RunTrace(request, None)
        saver = checkpoint.memory_storage().saver
        model = script([question()], [call("lookup")], "수정된 조건에서 확인하지 못했습니다.")

        def create():
            return agent(model, reader(lookup), allow_clarification=True, checkpointer=saver)

        original = create()
        waiting = await original.run(request, trace=trace, finish_trace=False)
        assert waiting.status == "waiting_clarification"
        pending = await original.pending_clarification(trace.run_id)
        answer = ClarificationAnswer(question_id=pending.question_id, text="1만5천원으로 바꿔 줘")
        resumed = create()
        result = await resumed.run(request, trace=trace, clarification_answer=answer)
        assert result.status == "completed" and trace.model_calls == 3
        final = model.ainvoke.await_args_list[-1].args[0]
        assert final[0].text.count(planner.GOAL_CHECK) == 1
        assert planner.ANSWER_CONTEXT in final[0].text
        assert request.goal in final[1].text and answer.text in final[3].text
        assert "두 곳 가능" in final[-1].text
        saved = await resumed.graph.aget_state(resumed._thread(trace.run_id))
        assert planner.GOAL_CHECK not in saved.values["messages"][0].text

    asyncio.run(scenario())


def test_goal_replay_never_contacts_a_model_or_reports_live_accuracy(monkeypatch):
    monkeypatch.setattr(goals, "create_openai_model", lambda **kw: pytest.fail("unexpected SDK"))
    report = asyncio.run(goals.compare())
    for summary in report["summary"].values():
        assert summary["accuracy"] is summary["usd"] is None
        assert summary["requests"] == 0
    for before, after in zip(report["rows"]["before"], report["rows"]["after"], strict=True):
        assert before["case"] == after["case"]
        assert before["decisions"] == after["decisions"] == 2
        assert before["reads"] == after["reads"] == ["listing"]
        assert (after["system_chars"] > before["system_chars"]) == (after["case"] != "simple")
        assert after["correct"] == (after["case"] in ("simple", "complete"))
        if after["case"] == "missing":
            assert after["unsupported"]


def test_goal_measurement_requires_evidence_and_counts_both_reads(api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    sent, replies = api
    replies.extend(
        [
            response(sdk_call("listing")),
            response(message("OXX")),
            response(sdk_call("listing")),
            response(dict(sdk_call("shipping"), call_id="call_2", id="fc_2")),
            response(message("OXX")),
        ]
    )

    async def scenario():
        model = goals.create_openai_model(model_id=goals.OPENAI_MODEL_ID)
        for enabled in (False, True):
            row = await goals.measure("supplement", enabled, model)
            assert row["correct"] == enabled
            assert row["requests"] == row["decisions"] == (3 if enabled else 2)
            assert row["inputs"] == 12 * row["requests"]
            assert row["outputs"] == 4 * row["requests"]
            assert row["usd"] == pytest.approx(0.000032 * row["requests"])

    asyncio.run(scenario())
    assert len(sent) == 5
