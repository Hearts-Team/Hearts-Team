"""일정 조회에는 소유자의 제목과 시각만 전달한다. 문의처와 허용 구간은 제외한다."""

import json
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from langchain_core.tools import tool
from langgraph.store.base import BaseStore
from pydantic import BaseModel

from app.contracts import Scope, TimeWindow, ToolOutcome
from app.contracts.agenda import AgendaEntry
from app.contracts.operations import ResourceReadError
from app.integration.agenda import Agenda

SEOUL = ZoneInfo("Asia/Seoul")
_WEEKDAYS = "월화수목금토일"
_DAY = (
    r"(오늘|어제|내일|모레|[0-9]{4}-[0-9]{2}-[0-9]{2}|"
    rf"(?:(?:지난|이번|다음) ?주 )?[{_WEEKDAYS}]요일)"
)
_SHOW = r"을? (?:알려|보여) ?(?:줘|주세요)"
_PERSONAL_DAY = re.compile(rf"{_DAY} (?:내|제) 일정(?: 조회|{_SHOW})?[.?!]?")
_BARE_DAY = re.compile(rf"{_DAY} 일정(?: 조회| 확인|{_SHOW})?[.?!]?")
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
    if match := re.fullmatch(rf"(지난주|이번주|다음주)?([{_WEEKDAYS}])요일", text):
        offset = _WEEKDAYS.index(match[2]) - today.weekday()
        if match[1]:
            offset += {"지난주": -7, "이번주": 0, "다음주": 7}[match[1]]
        else:
            offset %= 7
        return today + timedelta(days=offset)
    return date.fromisoformat(text)


def requested_day(goal: str) -> str | None:
    """날짜와 소유자를 직접 지정한 하루 조회만 허용한다. 변경·검색·요약은 제외한다."""
    match = _PERSONAL_DAY.fullmatch(goal.strip())
    return match[1] if match else None


def is_bare_day_query(goal: str) -> bool:
    """소유자를 생략한 하루 조회는 직접 조회하지 않는다."""
    return _BARE_DAY.fullmatch(goal.strip()) is not None


def _display(target: date, entries: list[AgendaEntry]) -> str:
    def stamp(value: datetime) -> str:
        local = value.astimezone(SEOUL)
        precision = "auto" if local.second or local.microsecond else "minutes"
        clock = local.time().isoformat(timespec=precision)
        return clock if local.date() == target else f"{local.date()} {clock}"

    lines = [f"{target} Hearts 일정과 마감 (한국 시간)"]
    for entry in entries:
        if entry.deadline:
            when = f"{stamp(entry.deadline)} 마감"
        else:
            assert entry.window is not None  # AgendaDraft.validate_time
            when = f"{stamp(entry.window.start)} – {stamp(entry.window.end)}"
        # 제목은 다른 지시나 결과로 해석하지 않고 한 줄의 인용문으로만 표시한다.
        lines.append(f"{when} · {json.dumps(entry.title, ensure_ascii=False)}")
    return "\n".join(lines)


class _ScheduleInput(BaseModel):
    day: str


def schedule_tool(
    store: BaseStore,
    owner: Scope,
    *,
    for_user: bool = False,
    reference: Callable[[AgendaEntry], str] | None = None,
):
    @tool(
        args_schema=_ScheduleInput, response_format="content_and_artifact", description=DESCRIPTION
    )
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
            if for_user:
                return "본인 일정을 읽지 못했습니다. 다시 시도해 주세요.", ToolOutcome.FAILED
            return "본인 일정을 읽지 못했습니다. 빈 일정으로 판단하지 마세요.", ToolOutcome.FAILED
        if not entries:
            return f"{target} Hearts에 저장된 일정이나 마감이 없습니다.", ToolOutcome.SUCCEEDED
        if for_user:
            return _display(target, entries), ToolOutcome.SUCCEEDED
        rows = [
            {
                "title": entry.title,
                **({"event_ref": reference(entry)} if reference and entry.window else {}),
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
        return json.dumps(rows, ensure_ascii=False, separators=(",", ":")), ToolOutcome.SUCCEEDED

    return get_schedule
