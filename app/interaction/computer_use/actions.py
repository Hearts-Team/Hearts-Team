"""The planner selects a candidate. Only the worker holds its DOM handle."""

import re
from datetime import date, datetime, time
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

FORM_ACTIONS = {"fill", "select", "check", "click", "date", "pick", "enter", "view", "lookup"}
SRT_HOME = "https://etk.srail.kr/main.do"
SITE_NAMES = {
    "search.naver.com": ("네이버",),
    "www.naver.com": ("네이버",),
    "www.dcinside.com": ("디시인사이드", "디시"),
    "map.naver.com": ("네이버지도",),
    "map.kakao.com": ("카카오맵", "카카오지도"),
    "www.korail.com": ("코레일", "ktx"),
    "etk.srail.kr": ("srt", "에스알티"),
}
SEARCH_PATHS = {"/search", "/search/", "/search.html", "/3/search.html", "/search.naver"}
PUBLIC_QUERY = re.compile(r"[\w가-힣 .,+()-]{1,100}")
PRIVATE = re.compile(r"\d(?:[- .]?\d){8,}|[a-z0-9_-]{28,}|password|token|비밀번호|인증번호", re.I)


def valid_date(value: str, kind: str) -> bool:
    """Use the same canonical values as native HTML controls. Never guess a year."""
    try:
        if kind == "date":
            return date.fromisoformat(value).isoformat() == value
        if kind == "month":
            return date.fromisoformat(value + "-01").isoformat() == value + "-01"
        if kind == "week":
            return bool(re.fullmatch(r"\d{4}-W\d{2}", value) and date.fromisoformat(value + "-1"))
        if kind in {"time", "datetime-local"}:
            parsed = (time if kind == "time" else datetime).fromisoformat(value)
            return parsed.tzinfo is None and parsed.isoformat(timespec="minutes") == value
    except ValueError:
        pass
    return False


def requested_date(value: str, goal: str, options: list[str]) -> bool:
    if value in goal:
        return True
    if not valid_date(value, "date"):
        return False
    day = date.fromisoformat(value)
    month_day = rf"0?{day.month}\s*월\s*0?{day.day}\s*일"
    if re.search(rf"(?<!\d){day.year}\s*년\s*{month_day}", goal):
        return True
    # A missing year can only be resolved from one currently available day.
    return (
        not re.search(r"\d{4}\s*년", goal)
        and sum(o.endswith(value[4:]) for o in options) == 1
        and bool(re.search(rf"(?<!\d){month_day}", goal))
    )


def requested_timetable(trip: dict, goal: str) -> bool:
    """Only a requested, directional public timetable query can enable the submit."""
    departure, arrival = trip.get("from"), trip.get("to")
    day = trip.get("day", "").replace(".", "-")
    if not departure or not arrival or departure == arrival or not valid_date(day, "date"):
        return False

    # A substring of another station and a reversed route are both ambiguous.
    def mentions(station):
        return list(re.finditer(rf"(?<![가-힣]){re.escape(station)}(?:역)?", goal))

    start, end = mentions(departure), mentions(arrival)
    return bool(
        requested_search(SRT_HOME, goal)
        and re.search(r"시간표|조회|잔여석|열차|기차|운행|schedule|timetable", goal, re.I)
        and not re.search(
            r"예매|예약|구매|결제|취소|환불|변경|로그인|말고|하지|지\s*마|왕복|\b(book|buy|pay|cancel|not|don't)\b",
            goal,
            re.I,
        )
        and len(start) == len(end) == 1
        and start[0].start() < end[0].start()
        and not re.match(r"\s*(도착|행|까지|←)", goal[start[0].end() :])
        and not re.match(r"\s*(출발|에서|부터)", goal[end[0].end() :])
        and requested_date(day, goal, [day])
    )


class NextStep(BaseModel):
    """One operation using only the current page's links or enabled controls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "follow",
        "scroll",
        "back",
        "wait",
        "fill",
        "select",
        "check",
        "click",
        "done",
        "view",
        "pick",
        "date",
        "enter",
        "lookup",
    ]
    index: int | None = Field(default=None, ge=0, lt=32)
    value: str | None = Field(default=None, min_length=1, max_length=100)

    def command(self, page: dict, goal: str | None = None) -> dict:
        """Validate on both sides of IPC. User intent is available only in the API."""
        if page.get("state") == "editing" and self.action in {"back", "done", "follow"}:
            raise ValueError("unconfirmed form")
        indexed = self.action in FORM_ACTIONS or self.action == "follow"
        if indexed != (self.index is not None):
            raise ValueError("unexpected index")
        if (self.action in {"fill", "select", "check", "pick", "date"}) != (self.value is not None):
            raise ValueError("unexpected value")
        if self.action == "follow" and self.index >= len(page["links"]):
            raise ValueError("unknown link")
        if self.action in FORM_ACTIONS:
            controls = page.get("controls", [])
            if self.index >= len(controls) or controls[self.index].get("action") != self.action:
                raise ValueError("unavailable control")
            if goal is not None and not requested_search(page["url"], goal):
                raise ValueError("search outside user request")
            control = controls[self.index]
            if self.action == "lookup" and (
                page.get("url") != SRT_HOME
                or page.get("state") != "ready"
                or control.get("frame")
                or not control.get("trip")
                or (goal is not None and not requested_timetable(control["trip"], goal))
            ):
                raise ValueError("unconfirmed timetable query")
            if self.action == "fill":
                if (
                    not self.value.strip()
                    or not PUBLIC_QUERY.fullmatch(self.value)
                    or PRIVATE.search(self.value)
                    or (goal is not None and self.value not in goal)
                ):
                    raise ValueError("expected a public term from the request")
            if self.action in {"select", "pick"} and control["options"].count(self.value) != 1:
                raise ValueError("unknown or ambiguous option")
            if self.action == "date":
                options = control.get("options", [])
                if (
                    not valid_date(self.value, control.get("format", "date"))
                    or ("options" in control and options.count(self.value) != 1)
                    or (goal is not None and not requested_date(self.value, goal, options))
                ):
                    raise ValueError("unknown or invalid date")
            if self.action == "pick" and goal is not None and self.value not in goal:
                raise ValueError("option must be requested")
            if self.action == "check" and self.value not in ("on", "off"):
                raise ValueError("invalid checkbox state")
        command = self.model_dump(exclude_none=True)
        if indexed and "revision" in page:
            command["revision"] = page["revision"]
        return command


def requested_search(url: str, goal: str) -> bool:
    """A model or a linked page cannot choose a third-party recipient for typed text."""
    host = urlsplit(url).hostname
    if (
        not host
        or re.search(r"검색하지|조회하지|입력하지|전송하지|do not search|don't search", goal, re.I)
        or not re.search(
            r"검색|찾아|조회|정렬|필터|재고|길찾기|경로|시간표|달력|날짜|search|filter|sort|find|calendar",
            goal,
            re.I,
        )
    ):
        return False
    return bool(
        re.search(rf"(?<![a-z0-9_.-]){re.escape(host)}(?![a-z0-9_.-])", goal, re.I)
        or any(name in "".join(goal.casefold().split()) for name in SITE_NAMES.get(host, ()))
    )


def explicit_filter(page: dict, goal: str) -> dict | None:
    """Resolve only literal, positive filter labels after the query was filled."""
    if (
        page.get("state") != "editing"
        or not requested_search(page["url"], goal)
        or re.search(
            r"없이|제외|말고|빼|하지|지\s*마|해제|아닌|없음|또는|혹은|\b(no|not|without|or|off|except)\b",
            goal,
            re.I,
        )
    ):
        return None
    controls = page.get("controls", [])
    if any(
        c.get("action") in {"view", "date", "pick", "enter"} or c.get("dynamic") for c in controls
    ):
        return None
    submit = [i for i, c in enumerate(controls) if c.get("action") == "click"]
    if len(submit) != 1 or not any(c.get("filled") for c in controls):
        return None

    def named(label):
        return len(label) >= 2 and re.search(rf"(?<!\w){re.escape(label)}(?!\w)", goal, re.I)

    confirmed = True
    for index, control in enumerate(controls):
        if control.get("action") == "select":
            matches = [label for label in control["options"] if named(label)]
            if len(matches) != 1:
                confirmed = False
            elif matches[0] != control["selected"]:
                return NextStep(action="select", index=index, value=matches[0]).command(page, goal)
        if control.get("action") == "check":
            if not named(control["name"]):
                confirmed = False
            elif not control["checked"]:
                return NextStep(action="check", index=index, value="on").command(page, goal)
    if confirmed:
        return NextStep(action="click", index=submit[0]).command(page, goal)
    return None


def step_tool(page: dict) -> dict:
    """Offer Nova only current operations. NextStep still validates every response."""
    actions = ["wait"]
    if page.get("state") != "editing":
        actions.extend(["back", "done"])
    if not page.get("at_end"):
        actions.append("scroll")
    if page["links"]:
        actions.append("follow")
    for control in page.get("controls", []):
        if (action := control.get("action")) and action not in actions:
            actions.append(action)
    # Nova v1 accepts a subset of JSON Schema.
    return {
        "name": "NextStep",
        "description": NextStep.__doc__,
        "parameters": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": actions},
                "index": {
                    "type": "integer",
                    "description": "links index for follow, controls index for form actions",
                },
                "value": {
                    "type": "string",
                    "description": "fill: user term, select/pick: exact label, date: requested ISO value, check: on/off",
                },
            },
        },
    }
