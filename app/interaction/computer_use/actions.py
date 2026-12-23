"""The planner selects a candidate. Only the worker holds its DOM handle."""

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

FORM_ACTIONS = {"fill", "select", "check", "click"}
SEARCH_PATHS = {"/search", "/search/", "/search.html", "/3/search.html", "/search.naver"}
PUBLIC_QUERY = re.compile(r"[\w가-힣 .,+()-]{1,100}")
PRIVATE = re.compile(r"\d(?:[- .]?\d){8,}|[a-z0-9_-]{28,}|password|token|비밀번호|인증번호", re.I)


class NextStep(BaseModel):
    """One operation using only the current page's links or enabled controls."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["follow", "scroll", "back", "wait", "fill", "select", "check", "click", "done"]
    index: int | None = Field(default=None, ge=0, lt=32)
    value: str | None = Field(default=None, min_length=1, max_length=100)

    def command(self, page: dict, goal: str | None = None) -> dict:
        """Validate on both sides of IPC. User intent is available only in the API."""
        if page.get("state") == "editing" and self.action in {"back", "done", "follow"}:
            raise ValueError("unconfirmed form")
        indexed = self.action in FORM_ACTIONS or self.action == "follow"
        if indexed != (self.index is not None):
            raise ValueError("unexpected index")
        if (self.action in {"fill", "select", "check"}) != (self.value is not None):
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
            if self.action == "fill":
                if (
                    not self.value.strip()
                    or not PUBLIC_QUERY.fullmatch(self.value)
                    or PRIVATE.search(self.value)
                    or (goal is not None and self.value not in goal)
                ):
                    raise ValueError("expected a public term from the request")
            if self.action == "select" and control["options"].count(self.value) != 1:
                raise ValueError("unknown or ambiguous option")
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
        or not re.search(r"검색|찾아|조회|정렬|필터|재고|search|filter|sort|find", goal, re.I)
    ):
        return False
    return bool(
        re.search(rf"(?<![a-z0-9_.-]){re.escape(host)}(?![a-z0-9_.-])", goal, re.I)
        or (host == "search.naver.com" and "네이버" in goal)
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
                    "description": "fill: user's search term, select: exact option label, check: on or off",
                },
            },
        },
    }
