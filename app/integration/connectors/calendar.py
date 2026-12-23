"""캘린더 서비스 연동."""

import json
from collections.abc import Callable

from langchain_core.tools import BaseTool, tool
from pydantic import JsonValue

ReadEvent = Callable[[str], dict[str, JsonValue]]


def read_event_tool(read_event: ReadEvent) -> BaseTool:
    """runtime에 ToolSpec으로 등록할 일정 조회 도구를 만든다.

    read_event는 지금은 mocks.integration.FakeCalendar.get이고, 나중에 Google Calendar 조회로 바뀐다.
    """

    @tool
    def read_calendar_event(event_id: str) -> str:
        """일정 ID로 캘린더의 현재 일정(제목, 시작 시각, revision)을 조회한다."""
        try:
            event = read_event(event_id)
        except KeyError:
            return "일정 없음"
        return json.dumps(event, ensure_ascii=False)

    return read_calendar_event
