import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage

from app.contracts import Action, Scope, Task, TaskStatus, ToolOutcome, Verdict, Verification
from app.contracts.interfaces import ToolSpec
from app.integration.connectors.calendar import read_event_tool
from app.integration.verification import verify
from app.runtime import AgentRuntime
from mocks.integration import FakeCalendar

NOW = datetime(2030, 4, 8, 11, 10, tzinfo=UTC)


@pytest.fixture
def calendar():
    return FakeCalendar({"interview": {"title": "면접", "start": "2030-04-08T13:00:00+09:00"}})


def move_to_two(calendar):
    """승인 당시 revision을 담은 '면접을 오후 2시로' 변경."""
    return Action(
        operation_id=uuid4(),
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4(), account_id=uuid4()),
        tool_name="calendar.update",
        arguments={"event_id": "interview", "changes": {"start": "2030-04-08T14:00:00+09:00"}},
        expected_revision=calendar.revision("interview"),
    )


def test_lost_response_after_change_is_applied(calendar):
    action = move_to_two(calendar)
    calendar.lose_next_response(applied=True)
    assert calendar.update(action).outcome == ToolOutcome.UNKNOWN

    result = verify(calendar.get, action, now=lambda: NOW)
    assert result.verdict == Verdict.APPLIED
    assert result.evidence["start"] == "2030-04-08T14:00:00+09:00"
    # 검증은 읽기만 한다. 변경 요청은 처음 한 번뿐이다.
    assert calendar.update_calls == 1


def test_lost_response_before_change_is_not_applied(calendar):
    action = move_to_two(calendar)
    calendar.lose_next_response(applied=False)
    calendar.update(action)

    result = verify(calendar.get, action, now=lambda: NOW)
    assert result.verdict == Verdict.NOT_APPLIED
    assert result.evidence["revision"] == action.expected_revision


def test_change_by_someone_else_is_unknown_not_a_guess(calendar):
    action = move_to_two(calendar)
    calendar.lose_next_response(applied=False)
    calendar.update(action)
    calendar.edit("interview", start="2030-04-08T15:00:00+09:00")

    result = verify(calendar.get, action, now=lambda: NOW)
    assert result.verdict == Verdict.UNKNOWN
    assert "다른 변경" in result.reason


def test_unreadable_source_is_unknown(calendar):
    action = move_to_two(calendar)
    calendar.offline = True
    assert verify(calendar.get, action, now=lambda: NOW).verdict == Verdict.UNKNOWN


def test_fake_calendar_applies_a_repeated_request_twice(calendar):
    """대역도 실제 서비스처럼 중복을 막지 않는다. 중복 방지를 대역에 기대면 안 된다."""
    action = move_to_two(calendar)
    calendar.update(action)
    calendar.update(action)
    assert calendar.update_calls == 2
    assert calendar.revision("interview") == "r3"


def test_verification_round_trips_as_contract(calendar):
    result = verify(calendar.get, move_to_two(calendar), now=lambda: NOW)
    assert Verification.model_validate_json(result.model_dump_json()) == result


def test_read_tool_plugs_into_runtime(calendar):
    model = Mock(spec=BaseChatModel)
    model.bind_tools.return_value = model
    call = {"name": "read_calendar_event", "args": {"event_id": "interview"}, "id": "a"}
    model.ainvoke = AsyncMock(
        side_effect=[AIMessage(content="", tool_calls=[call]), AIMessage(content="오후 1시 면접")]
    )
    task = Task(
        task_id=uuid4(),
        scope=Scope(user_id=uuid4(), assistant_id=uuid4()),
        source="user",
        goal="면접 시간 알려 줘",
    )

    runtime = AgentRuntime(
        model, tools=[ToolSpec(tool=read_event_tool(calendar.get), needs_approval=False)]
    )
    result = asyncio.run(runtime.run(task))

    assert result.status == TaskStatus.COMPLETED
    observed = [m.text for m in model.ainvoke.call_args.args[0] if isinstance(m, ToolMessage)]
    assert json.loads(observed[0])["start"] == "2030-04-08T13:00:00+09:00"
