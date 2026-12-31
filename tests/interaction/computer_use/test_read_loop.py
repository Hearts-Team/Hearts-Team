"""실제 브라우저 드라이버에 가상 관찰을 전달하고 다음 명령과 판단 횟수를 센다."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage

from app.contracts import Scope, Task, TaskStatus
from app.contracts.interfaces import ToolSpec
from app.interaction.computer_use.agent import Planner, browser_spec
from app.interaction.computer_use.driver import BrowserDriver
from app.interaction.computer_use.title import installation_goal, title_goal
from app.interaction.computer_use.verification import Evidence
from app.runtime.demo import schedule_tool
from app.runtime.read_loop import ReadGoal, ReadOption, run_read_loop, run_read_request
from tests.runtime.run_helpers import model_with

START = "https://example.com/"
DOCUMENT = "https://example.com/docs"


def page(url):
    return dict(
        url=url,
        title="Installation",
        text="private-body",
        links=["Get started"],
        jpeg="private-frame",
        at_end=False,
    )


@pytest.mark.parametrize(
    ("location", "observation", "complete"),
    [
        pytest.param(START, {}, True, id="first"),
        pytest.param(DOCUMENT, {}, True, id="arrived"),
        pytest.param("https://example.com/another", {}, False, id="different"),
        pytest.param(DOCUMENT, {"state": "loading"}, False, id="loading"),
        pytest.param(DOCUMENT, {"state": "stale"}, False, id="stale"),
        pytest.param(DOCUMENT, {"state": "empty"}, False, id="empty"),
        pytest.param(DOCUMENT, {"title": " "}, False, id="missing-title"),
    ],
)
def test_title_requires_the_right_page_and_stops_before_next_plan(
    monkeypatch, location, observation, complete
):
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=f"{START} "
        + ("" if location == START else "Get started 링크를 열고 ")
        + "문서 제목과 월요일 일정을 알려줘",
    )
    pages = [page(START), page(DOCUMENT) | observation]
    commands, events, found = [], [], []

    async def observe(driver):
        commands.append(driver.action["action"])
        driver.timings.steps += 1
        driver.response = pages.pop(0)

    monkeypatch.setattr(BrowserDriver, "act_one", observe)
    planner = Mock(side_effect=AssertionError("불필요한 탐색 모델 호출"))
    browser = browser_spec(planner, task, lambda *args: None)
    browser = replace(browser, stepper=replace(browser.stepper, max_steps=2))
    schedule = schedule_tool(lambda day, text: found.append(day))
    model = model_with(
        AIMessage(
            content="",
            tool_calls=[
                {"id": "b", "name": "browser_use", "args": {"target": START}},
                {"id": "c", "name": schedule.name, "args": {"day": "월요일"}},
            ],
        )
    )
    result = asyncio.run(
        run_read_loop(
            task,
            model,
            tools=[browser, ToolSpec(tool=schedule, needs_approval=False)],
            goals=[
                title_goal(task, start=START, destination=location),
                ReadGoal(
                    task=task,
                    label="일정",
                    tool=schedule.name,
                    arguments={"day": "월요일"},
                    answer=lambda value: value if value == "오후 2시 면접" else None,
                ),
            ],
            on_event=events.append,
        )
    )
    assert commands == (["open"] if location == START else ["open", "follow"])
    assert found == ["월요일"] and "오후 2시 면접" in result.message
    assert events[-1].tool_calls == 2 and model.ainvoke.await_count == 1
    planner.assert_not_called()
    assert "private-" not in result.message + str(events)
    assert events[-1].event_type == "task_completed" and events[-1].failure is None
    if complete:
        assert result.status == TaskStatus.COMPLETED
        assert "Installation" in result.message and location in result.message
    else:
        assert result.status == TaskStatus.PARTIAL_FAILED
        assert "Installation" not in result.message
        assert "문서 제목" in result.message
        if observation.get("state") != "empty":
            assert "웹 조회 단계 한도" in result.message
            assert any(event.tool_outcome == "partial" for event in events)


@pytest.mark.parametrize(
    ("observations", "title", "command"),
    [
        pytest.param([{"text": "pip install example"}], True, True, id="together"),
        pytest.param([{}, {"text": "pip install example"}], True, True, id="after-scroll"),
        pytest.param([{}], True, False, id="title-only"),
        pytest.param(
            [{"title": "", "text": "pip install example"}], False, True, id="command-only"
        ),
        pytest.param(
            [{"text": "pip install example\nnpm install other"}], True, False, id="ambiguous"
        ),
        pytest.param(
            [{"text": "pip install example && private-body"}], True, False, id="extra-action"
        ),
        pytest.param(
            [{"text": "private-body pip install example"}], True, False, id="no-line-boundary"
        ),
        pytest.param(
            [{"text": "pip install example".rjust(900)}], True, False, id="possibly-truncated"
        ),
        pytest.param(
            [
                {},
                {
                    "url": f"{DOCUMENT}?other=1",
                    "title": "private-different",
                    "text": "pip install example",
                },
            ],
            True,
            False,
            id="different-source-before-query-removal",
        ),
        pytest.param(
            [{}, {"url": f"{DOCUMENT}?other=1", "title": "private-different", "discard": True}],
            False,
            False,
            id="discarded",
        ),
        pytest.param(
            [{"frames": [{"url": DOCUMENT, "text": "pip install example"}]}],
            True,
            False,
            id="iframe",
        ),
    ],
)
def test_one_document_call_verifies_each_field_before_stopping(
    monkeypatch, observations, title, command
):
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=f"{DOCUMENT} 문서 제목과 설치 명령을 알려줘",
    )
    commands, events = [], []

    async def observe(driver):
        commands.append(driver.action["action"])
        driver.timings.steps += 1
        driver.response = page(DOCUMENT) | observations[len(commands) - 1]
        if driver.response.pop("discard", False):
            driver.evidence.before("fill", DOCUMENT)

    monkeypatch.setattr(BrowserDriver, "act_one", observe)
    choose = AsyncMock(return_value={"action": "scroll"})
    monkeypatch.setattr(Planner, "choose", choose)
    planner = Mock(side_effect=AssertionError("실제 브라우저 모델 호출"))
    browser = browser_spec(planner, task, lambda *args: None)
    # 두 항목을 확인한 뒤에는 다음 탐색 단계가 남아 있어도 곧바로 끝내야 한다.
    limit = 3 if title and command else len(observations)
    browser = replace(browser, stepper=replace(browser.stepper, max_steps=limit))
    part = {"text": task.goal, "choices": ["문서 제목", "설치 명령"], "remainder": "none"}
    model = model_with(
        AIMessage(
            content="",
            tool_calls=[{"id": "b", "name": "ReadPlan", "args": {"parts": [part]}}],
        )
    )

    def option(goal):
        def match(request, text):
            if request != task or request.constraints or DOCUMENT not in request.goal:
                return "denied"
            return "required" if goal.label in text else "denied"

        return ReadOption(goal.label, goal, match)

    report = asyncio.run(
        run_read_request(
            task,
            model,
            tools=[browser],
            coverage=lambda request, labels: (
                "complete"
                if request == task and labels == ("문서 제목", "설치 명령")
                else "unclear"
            ),
            options=[
                option(title_goal(task, start=DOCUMENT, destination=DOCUMENT)),
                option(installation_goal(task, start=DOCUMENT, destination=DOCUMENT)),
            ],
            on_event=events.append,
        )
    )

    result = report.result
    assert [item.status == "met" for item in report.items] == [title, command]
    assert commands == (["open", "scroll"] if len(observations) == 2 else ["open"])
    assert choose.await_count == len(observations) - 1
    assert events[-1].tool_calls == 1 and model.ainvoke.await_count == 1
    planner.assert_not_called()
    assert ("Installation" in result.message) is title
    assert ("pip install example" in result.message) is command
    assert (DOCUMENT in result.message) is (title or command)
    assert "private-" not in result.message + str(events)
    if title and command:
        assert result.status == TaskStatus.COMPLETED
    elif title or command:
        assert result.status == TaskStatus.PARTIAL_FAILED
        assert ("설치 명령" if title else "문서 제목") in result.message
        assert "웹 조회 단계 한도" in result.message
        assert any(event.tool_outcome == "partial" for event in events)
    else:
        assert result.status == TaskStatus.FAILED


def test_title_stays_bound_to_the_original_record_after_filtering():
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=f"{START}에서 문서 제목을 확인해줘",
    )
    evidence = Evidence()
    evidence.observe(page(START), "open")
    evidence.observe(page(DOCUMENT), "follow")
    driver = Mock(
        spec=BrowserDriver,
        task=task,
        page=page(DOCUMENT),
        evidence=evidence,
        pending_link_error=False,
    )
    goal = title_goal(task, start=START, destination=DOCUMENT)
    proof = goal.observe(driver)
    assert proof and proof.current()
    evidence.observe(page(START), "back")
    evidence.before("fill", START)
    assert [record["url"] for record in evidence.pages] == [DOCUMENT]
    data, _ = evidence.result("step_limit", lambda *args: None)
    assert proof.current() and "Installation" in proof.partial_answer(data)
    evidence.before("fill", DOCUMENT)
    evidence.observe(page(f"{DOCUMENT}?other=1"), "follow")
    # 최종 자료는 같아 보여도 원 관찰이 교체되면 공개하지 않는다.
    replacement, _ = evidence.result("step_limit", lambda *args: None)
    assert data == replacement
    assert not proof.current() and proof.partial_answer(replacement) is None


def test_step_requires_an_observation_before_model_and_tool():
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal=f"{DOCUMENT} 제목",
    )
    browser = browser_spec(Mock(), task, lambda *args: None)
    goal = title_goal(task, start=DOCUMENT, destination=DOCUMENT)
    model = model_with()
    with pytest.raises(ValueError, match="관찰"):
        asyncio.run(
            run_read_loop(
                task,
                model,
                tools=[browser],
                goals=[replace(goal, observe=None, partial_answer=str)],
            )
        )
    model.ainvoke.assert_not_awaited()
