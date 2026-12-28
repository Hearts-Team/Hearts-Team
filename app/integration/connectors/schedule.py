"""일정 조회에는 소유자의 제목과 시각만 전달한다. 문의처와 허용 구간은 제외한다."""

import json
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from langchain_core.tools import tool
from langgraph.store.base import BaseStore

from app.contracts import Scope, TimeWindow, ToolOutcome
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda

SEOUL = ZoneInfo("Asia/Seoul")
DESCRIPTION = (
    "Hearts에 저장된 본인의 하루 일정과 마감을 조회한다. "
    "day는 한국 시간 기준 YYYY-MM-DD, 오늘, 내일, 모레, 어제 또는 요일이다. "
    "요일은 오늘을 포함해 다음에 오는 날이다. 이번 주, 다음 주, 지난 주도 지정할 수 있다."
)


def resolve_day(text: str, today: date) -> date:
    text = re.sub(r"\s+", "", text)
    relative = {"어제": -1, "오늘": 0, "내일": 1, "모레": 2}
    if text in relative:
        return today + timedelta(days=relative[text])
    if match := re.fullmatch(r"(지난주|이번주|다음주)?([월화수목금토일])요일", text):
        offset = "월화수목금토일".index(match[2]) - today.weekday()
        if match[1]:
            offset += {"지난주": -7, "이번주": 0, "다음주": 7}[match[1]]
        else:
            offset %= 7
        return today + timedelta(days=offset)
    return date.fromisoformat(text)


def schedule_tool(store: BaseStore, owner: Scope):
    @tool(response_format="content_and_artifact", description=DESCRIPTION)
    async def get_schedule(day: str) -> tuple[str, ToolOutcome]:
        try:
            target = resolve_day(day, datetime.now(SEOUL).date())
            start = datetime.combine(target, time.min, SEOUL)
            period = TimeWindow(start=start, end=start + timedelta(days=1))
            if target.year == 1:
                raise ValueError
        except (ValueError, OverflowError):
            return "조회할 날짜를 YYYY-MM-DD로 확인하세요.", ToolOutcome.FAILED
        try:
            entries = await Agenda(store, owner).entries(period)
        except ResourceReadError:
            return "본인 일정을 읽지 못했습니다. 빈 일정으로 판단하지 마세요.", ToolOutcome.FAILED
        if not entries:
            return f"{target} Hearts에 저장된 일정이나 마감이 없습니다.", ToolOutcome.SUCCEEDED
        rows = [
            {
                "title": entry.title,
                **(
                    {"deadline": entry.deadline.astimezone(SEOUL).isoformat()}
                    if entry.deadline
                    else {
                        "start": entry.window.start.astimezone(SEOUL).isoformat(),
                        "end": entry.window.end.astimezone(SEOUL).isoformat(),
                    }
                ),
            }
            for entry in entries
        ]
        return json.dumps(rows, ensure_ascii=False), ToolOutcome.SUCCEEDED

    return get_schedule
