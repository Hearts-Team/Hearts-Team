"""The planner selects a candidate. Only the worker holds its DOM handle."""

import re
from datetime import date, datetime, time
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import intent

FORM_ACTIONS = {"fill", "select", "check", "click", "date", "pick", "enter", "view"}
SITE_NAMES = {
    "search.naver.com": ("네이버",),
    "www.naver.com": ("네이버",),
    "www.dcinside.com": ("디시인사이드", "디시"),
    "map.naver.com": ("네이버지도",),
    "map.kakao.com": ("카카오맵", "카카오지도"),
    "www.korail.com": ("코레일", "ktx"),
    "etk.srail.kr": ("srt", "에스알티"),
    "www.google.com/maps": ("구글지도", "구글맵", "googlemaps"),
}
# A GET request can still change something. A search never needs one of these words
# in its path or in a field that a page adds.
ACTION_WORD = re.compile(
    r"(?:^|[\W_])(?:delete|remove|cart|checkout|confirm|order|pay(?:ment)?|log-?(?:in|out)|"
    r"sign-?(?:in|up|out)|register|(?:un)?subscribe)(?:$|[\W_])",
    re.I,
)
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


class NextStep(BaseModel):
    """One operation using only the current page's links or enabled controls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal[
        "follow",
        "scroll",
        "find",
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
    ]
    index: int | None = Field(default=None, ge=0, lt=32)
    value: str | None = Field(default=None, min_length=1, max_length=100)
    # Written before the action so the page is checked against the request first.
    # It never reaches the worker or counts as evidence.
    answer: str | None = Field(default=None, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def drop_written_null(cls, data):
        """Nova writes an unused argument as "" or "null". Any other extra value is still refused."""
        if (
            isinstance(data, dict)
            and data.get("action") in {"follow", "scroll", "back", "wait", "done"}
            and data.get("value") in ("", "null")
        ):
            return {k: v for k, v in data.items() if k != "value"}
        return data

    def command(self, page: dict, goal: str | None = None) -> dict:
        """Validate on both sides of IPC. User intent is available only in the API."""
        if page.get("state") == "editing" and self.action in {
            "back",
            "done",
            "follow",
            "find",
        }:
            raise ValueError("unconfirmed form")
        if self.action == "back" and not page.get("can_go_back", True):
            raise ValueError("no previous page")
        indexed = self.action in FORM_ACTIONS or self.action == "follow"
        if indexed != (self.index is not None):
            raise ValueError("unexpected index")
        if (self.action in {"fill", "select", "check", "pick", "date", "find"}) != (
            self.value is not None
        ):
            raise ValueError("unexpected value")
        if self.action == "find" and not self.value.strip():
            raise ValueError("expected a word to find")
        if self.action == "follow" and self.index >= len(page["links"]):
            raise ValueError("unknown link")
        if self.action in FORM_ACTIONS:
            controls = page.get("controls", [])
            if self.index >= len(controls) or controls[self.index].get("action") != self.action:
                raise ValueError("unavailable control")
            if goal is not None and not requested_search(page["url"], goal):
                raise ValueError("search outside user request")
            control = controls[self.index]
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


def google_maps(url: str) -> bool:
    """Google Maps shares its host with web search, so its path is part of its name."""
    parts = urlsplit(url)
    if parts.hostname == "maps.google.com":
        return True
    return parts.hostname in {"google.com", "www.google.com"} and (
        parts.path == "/maps" or parts.path.startswith("/maps/")
    )


def site_names(url: str) -> tuple[str, ...]:
    return SITE_NAMES.get("www.google.com/maps" if google_maps(url) else urlsplit(url).hostname, ())


def _site_address(url: str) -> str:
    """The pattern for the site's address in a request. Neither Google site stands for the other."""
    if google_maps(url):
        return r"(?:(?:www\.)?google\.com/maps|maps\.google\.com)(?![a-z0-9_.-])"
    host = urlsplit(url).hostname
    other = r"(?!/maps(?![a-z0-9_.-]))" if host in {"google.com", "www.google.com"} else ""
    return re.escape(host) + r"(?![a-z0-9_.-])" + other


def requested_search(url: str, goal: str) -> bool:
    """A model or a linked page cannot choose a third-party recipient for typed text."""
    host = urlsplit(url).hostname
    if (
        not host
        or re.search(r"검색하지|조회하지|입력하지|전송하지|do not search|don't search", goal, re.I)
        or not re.search(
            r"검색|찾아|조회|정렬|필터|재고|길찾기|경로|시간표|달력|날짜|얼마나\s*걸|소요\s*시간|"
            r"가는\s*(?:길|법|방법)|search|filter|sort|find|calendar|directions|how long",
            goal,
            re.I,
        )
    ):
        return False
    return bool(
        re.search(rf"(?<![a-z0-9_.-]){_site_address(url)}", goal, re.I)
        or any(name in "".join(goal.casefold().split()) for name in site_names(url))
    )


def explicit_filter(page: dict, goal: str, previous: dict | None = None) -> dict | None:
    """Propose one operation from the current view, subject to normal NextStep checks."""
    state = page.get("state")
    if state not in {"ready", "editing"} or not requested_search(page["url"], goal):
        return None
    host = urlsplit(page["url"]).hostname
    term = intent.query(goal, host, site_names(page["url"]))
    text = goal.split("검색", 1)[-1] if term else goal
    if intent.uncertain(text):
        return None
    controls = page.get("controls", [])
    form = page.get("form", {})
    previous = previous or {}

    def command(action, index, value=None):
        try:
            return NextStep(action=action, index=index, value=value).command(page, goal)
        except ValueError:
            return None

    if state == "ready":
        calendars = [
            i
            for i, c in enumerate(controls)
            if c.get("action") == "date" and c.get("role") == "grid"
        ]
        if len(calendars) == 1 and previous.get("action") in (None, "open", "view"):
            options = controls[calendars[0]]["options"]
            matches = [day for day in options if requested_date(day, text, options)]
            if len(matches) == 1:
                return command("date", calendars[0], matches[0])
            return None
        if not term or previous.get("action") != "open" or page.get("revision") != 1:
            return None
        fields = [i for i, c in enumerate(controls) if c.get("action") == "fill"]
        if len(fields) == 1 and (form.get("fill") == fields[0] or page.get("quick_search")):
            if not controls[fields[0]].get("filled"):
                return command("fill", fields[0], term)
        return None

    if (
        page.get("quick_search")
        and term
        and previous.get("action") == "fill"
        and previous["value"] == term
    ):
        entries = [i for i, c in enumerate(controls) if c.get("action") == "enter"]
        if len(entries) == 1:
            return command("enter", entries[0])
    if page.get("form_continues") is False or not form or not controls[form["fill"]].get("filled"):
        return None
    extras = [i for i, c in enumerate(controls) if c.get("action") and i not in form.values()]
    if extras:
        # Only the list attached to our own input may be selected automatically.
        option = controls[extras[0]]
        if (
            len(extras) == 1
            and option.get("autocomplete")
            and option["action"] == "pick"
            and option["name"] == controls[form["fill"]]["name"]
            and option.get("frame") == controls[form["fill"]].get("frame")
            and previous.get("action") == "fill"
            and previous.get("value") in option["options"]
        ):
            return command("pick", extras[0], previous["value"])
        return None
    if controls[form["fill"]].get("dynamic") and previous.get("action") == "fill":
        return None
    return _form_filter(form, controls, text, command)


def _form_filter(form, controls, text, command):
    date_fields = [k for k in form if k.startswith("date:")]
    days = intent.dates(text, date_fields)
    if date_fields and not days:
        return None
    for field, value in days.items():
        index = form[field]
        if not controls[index].get("filled"):
            return command("date", index, value)
        if not controls[index].get("verified"):
            return None

    confirmed = True
    if "select" in form:
        index = form["select"]
        control = controls[index]
        matches = [label for label in control["options"] if intent.matches_sort(text, label)]
        if len(matches) != 1:
            confirmed = False
        elif matches[0] != control["selected"]:
            return command("select", index, matches[0])
    if "check" in form:
        index = form["check"]
        control = controls[index]
        if not intent.stock_requested(text, control["name"]):
            confirmed = False
        elif not control["checked"]:
            return command("check", index, "on")
    if confirmed:
        return command("click", form["click"])
    return None


def available_actions(page: dict) -> list[str]:
    """The model and the preflight check must use the same set of operations."""
    actions = ["wait"]
    if page.get("state") != "editing":
        actions.extend(["done", "find"])
        if page.get("can_go_back", True):
            actions.append("back")
    if not page.get("at_end"):
        actions.append("scroll")
    if page["links"]:
        actions.append("follow")
    for control in page.get("controls", []):
        if (action := control.get("action")) and action not in actions:
            actions.append(action)
    return actions


def step_tool(page: dict) -> dict:
    """Offer only current operations. NextStep still validates every response."""
    actions = available_actions(page)
    judged = {}
    if "done" in actions:
        judged["answer"] = {
            "type": "string",
            "description": "Quote the part of page.text that answers the user's request. "
            "Empty string if page.text does not contain it.",
        }
    # Nova v1 accepts a subset of JSON Schema.
    return {
        "name": "NextStep",
        "description": NextStep.__doc__,
        "parameters": {
            "type": "object",
            "required": [*judged, "action"],
            "properties": {
                **judged,
                "action": {"type": "string", "enum": actions},
                "index": {
                    "type": "integer",
                    "description": "links index for follow, controls index for form actions",
                },
                "value": {
                    "type": "string",
                    "description": "fill: user term, select/pick: exact label, date: requested ISO value, "
                    "check: on/off, find: short text to look for in the whole page, like Ctrl+F. "
                    "The same find again goes to the next match",
                },
            },
        },
    }
