"""승인한 버전이 달라지면 원본을 덮지 않는다. 마지막 조회 뒤의 편집도 포함한다."""

import asyncio

import pytest

from app.runtime.check_calendar import verify_calendar
from app.runtime.executor import execute_change
from mocks.memory import FakeOperationStore
from tests.integration.test_google_calendar import DENTAL, PERIOD, change
from tests.memory.lab.calendar_origin import CalendarOrigin
from tests.runtime.test_check_calendar import CalendarCase

OUTSIDE = {"start": "2030-04-09T19:00:00+09:00", "end": "2030-04-09T20:00:00+09:00"}


@pytest.mark.parametrize(
    "edit,expected",
    [
        ("none", ["proposal", "read", "attempt", "apply", "response"]),
        ("waiting", ["proposal", "external", "read"]),
        ("after_read", ["proposal", "read", "external", "attempt", "conflict"]),
    ],
)
def test_approved_snapshot_does_not_authorize_overwriting_an_edit(edit, expected):
    async def scenario():
        original = change()
        source = CalendarOrigin(original)

        def dispatch(method, target, condition, body):
            if method == "GET" and target == "events":
                source.record("proposal")
                return 200, {"items": [source.event]}
            result = source.handle(method, target, condition, body)
            if method == "GET" and edit == "after_read":
                source.edit(**OUTSIDE)
            return result

        calendar = source.connector(transport=dispatch)
        (event,) = (await calendar.list_events(original.scope, PERIOD)).events
        assert event.event_id == DENTAL["id"]
        action = original.model_copy(update={"expected_revision": event.revision})
        if edit == "waiting":
            source.edit(**OUTSIDE)
        result = await execute_change(action, FakeOperationStore(), calendar)
        assert source.history == expected
        assert result.outcome == ("succeeded" if edit == "none" else "failed")
        attempts = [r.condition for r in source.log if r.kind == "attempt"]
        assert attempts == ([] if edit == "waiting" else [event.revision])
        final = action.arguments["changes"] if edit == "none" else OUTSIDE
        assert source.log[-1].start == final["start"] and source.log[-1].end == final["end"]
        assert source.log[-1].marker == (str(action.operation_id) if edit == "none" else None)

    asyncio.run(scenario())


@pytest.mark.parametrize("conditional", [True, False])
def test_booking_rechecks_conditional_support_after_approval(conditional):
    case = CalendarCase()

    async def scenario():
        scene = case.scene
        await verify_calendar(*case.args, scene.now)
        support = scene.target.calendar_support.model_copy(
            update={"conditional_revision": conditional}
        )
        target = scene.target.model_copy(update={"calendar_support": support})
        case.resources.targets[scene.basis.source.resource_id] = (target,)
        result = await case.invoke()
        assert result.outcome == ("succeeded" if conditional else "failed")
        assert case.resources.update_calls == int(conditional)
        assert (await case.invoke(recover=True)).outcome == result.outcome
        assert case.resources.update_calls == int(conditional)

    asyncio.run(scenario())
