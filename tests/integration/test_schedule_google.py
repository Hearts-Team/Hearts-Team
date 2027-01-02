"""Hearts 일정과 본인이 연결한 Google 일정을 함께 답한다. 실제 계정과 네트워크를 쓰지 않는다."""

import asyncio
import json
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.contracts import Scope, TimeWindow, ToolOutcome
from app.contracts.agenda import AgendaEntry
from app.contracts.notification import CalendarEvent
from app.contracts.operations import ResourceReadError
from app.integration.connectors import schedule
from app.integration.connectors.google_calendar import ListedEvent

SEOUL = ZoneInfo("Asia/Seoul")
DAY = "2034-04-16"


def window(start: str, end: str, last: str = DAY) -> TimeWindow:
    return TimeWindow(
        start=datetime.fromisoformat(f"{DAY}T{start}").replace(tzinfo=SEOUL),
        end=datetime.fromisoformat(f"{last}T{end}").replace(tzinfo=SEOUL),
    )


def listed(title: str, when: TimeWindow, all_day: bool = False) -> ListedEvent:
    event = CalendarEvent(event_id="secret-id", revision="secret-tag", title=title, window=when)
    return ListedEvent(event, all_day, "비공개 장소", "비공개 설명")


def ask(monkeypatch, entries=(), google=None, for_user=False):
    class Agenda:
        def __init__(self, store, owner):
            pass

        async def entries(self, period):
            return list(entries)

    monkeypatch.setattr(schedule, "Agenda", Agenda)
    owner = Scope(user_id=uuid4(), assistant_id=uuid4())
    tool = schedule.schedule_tool(None, owner, for_user=for_user, google=google)
    call = {"name": tool.name, "args": {"day": DAY}, "id": "1", "type": "tool_call"}
    result = asyncio.run(tool.ainvoke(call))
    assert result.artifact == ToolOutcome.SUCCEEDED
    return result.content


def hearts(title: str, when: TimeWindow) -> AgendaEntry:
    return AgendaEntry(event_id=uuid4(), revision=uuid4(), title=title, window=when)


def reader(*rows, error=None):
    async def read(period):
        assert period == window("00:00", "00:00", "2034-04-17")
        if error:
            raise error
        return rows

    return read


def test_google_events_join_in_time_order_without_ids_or_details(monkeypatch):
    meal = window("12:00", "13:00")
    entries = [hearts("점심", meal)]
    google = reader(
        listed("휴가", window("00:00", "00:00", "2034-04-17"), all_day=True),
        listed("회의", window("09:00", "10:00")),
        listed(" 점심 ", meal),
        listed("가" * 300, window("15:00", "16:00")),
    )
    shown = ask(monkeypatch, entries, google, for_user=True)
    assert shown.splitlines() == [
        f"{DAY} Hearts와 Google 일정과 마감 (한국 시간)",
        '종일 · "휴가" · Google',
        '09:00 – 10:00 · "회의" · Google',
        '12:00 – 13:00 · "점심"',
        f'15:00 – 16:00 · "{"가" * 200}" · Google',
    ]
    rows = json.loads(ask(monkeypatch, entries, google))
    assert [row["title"] for row in rows] == ["점심", "휴가", "회의", "가" * 200]
    assert rows[2] == {
        "title": "회의",
        "start": f"{DAY}T09:00:00+09:00",
        "end": f"{DAY}T10:00:00+09:00",
        "calendar": "google",
    }
    assert rows[1]["all_day"]
    assert not any(word in shown + str(rows) for word in ("secret", "비공개"))


@pytest.mark.parametrize("for_user", [True, False])
def test_an_unread_calendar_is_never_an_empty_day(monkeypatch, for_user):
    def answer(google, entries=()):
        return ask(monkeypatch, entries, google, for_user)

    nothing = f"{DAY} Hearts에 저장된 일정이나 마감이 없습니다."
    assert answer(None) == nothing

    async def never_linked(period):
        return None

    assert answer(never_linked) == nothing
    assert answer(reader()) == f"{DAY} Hearts와 Google 캘린더에 일정이나 마감이 없습니다."
    for code in ("revoked", "unavailable"):
        lost = reader(error=ResourceReadError(code))
        assert answer(lost) == f"{nothing}\n{schedule._UNREAD}"
        kept = answer(lost, [hearts("점심", window("12:00", "13:00"))])
        assert "점심" in kept and kept.endswith(schedule._UNREAD)
