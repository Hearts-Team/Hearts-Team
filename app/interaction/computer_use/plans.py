"""A short, per-request plan. Only one validated NextStep ever crosses the worker socket."""

from copy import deepcopy
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from .actions import NextStep, step_tool

MAX_PLAN = 3
EDIT = {"fill", "date", "select", "check"}


def can_plan(page: dict) -> bool:
    """Only a complete static GET search form can support multiple operations."""
    form = page.get("form")
    if (
        not form
        or page.get("state") not in {"ready", "editing"}
        or page.get("form_continues") is False
        or not page.get("revision")
    ):
        return False
    controls = page["controls"]
    query = controls[form["fill"]]
    if query.get("dynamic") or (page["state"] == "ready" and query.get("filled")):
        return False
    active = {i for i, c in enumerate(controls) if c.get("action")}
    return len(active) >= 2 and active.issubset(form.values())


def plan_tool(page: dict) -> dict:
    """One tool call, even when Nova proposes multiple actions."""
    step = step_tool(page)
    return {
        "name": "NextPlan",
        "description": f"Choose 1 to {MAX_PLAN} actions in order. Only group edits on the same form.",
        "parameters": {
            "type": "object",
            "required": ["actions"],
            "properties": {
                "actions": {"type": "array", "items": step["parameters"]},
            },
        },
    }


class NextPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    actions: list[NextStep] = Field(min_length=1, max_length=MAX_PLAN)

    def prepare(self, page: dict, goal: str) -> list[NextStep]:
        """Preflight the entire reply before running even its first command."""
        if not can_plan(page):
            raise ValueError("no stable form")
        for step in self.actions:
            step.command(page, goal)
        if len(self.actions) == 1:
            return self.actions
        if len({s.index for s in self.actions}) != len(self.actions):
            raise ValueError("duplicate field")
        remaining = []
        for i, step in enumerate(self.actions):
            if step.index not in page["form"].values() or step.action not in EDIT | {"click"}:
                raise ValueError("unrelated action")
            if step.action == "click" and i != len(self.actions) - 1:
                raise ValueError("submit must be last")
            if step.action == "fill" and i:
                raise ValueError("fill must be first")
            field = page["controls"][step.index]
            if step.action == "select" and field["selected"] == step.value:
                continue
            if step.action == "check" and field["checked"] == (step.value == "on"):
                continue
            if step.action == "date" and field["filled"]:
                raise ValueError("unknown current date")
            remaining.append(step)
        if not remaining:
            raise ValueError("already applied")
        return remaining


@dataclass
class Pending:
    """Expected public state after the last edit, plus unexecuted choices."""

    steps: list[NextStep]
    url: str
    revision: int
    form: dict
    expected: list[dict]

    @classmethod
    def after(cls, steps: list[NextStep], page: dict):
        if len(steps) == 1:
            return None
        step = steps[0]
        expected = deepcopy(page["controls"])
        field = expected[step.index]
        if step.action == "fill":
            field.pop("action")
            field["filled"] = True
            expected[page["form"]["click"]]["action"] = "click"
        elif step.action == "date":
            field.update(filled=True, verified=True)
        elif step.action == "select":
            field["selected"] = step.value
        elif step.action == "check":
            field["checked"] = step.value == "on"
        return cls(steps[1:], page["url"], page["revision"] + 1, page["form"].copy(), expected)

    def confirmed(self, page: dict) -> bool:
        # The worker checks identity and private values. Never infer continuity
        # from a matching index, URL or accessible label alone.
        return (
            page.get("form_continues") is True
            and page.get("state") == "editing"
            and page["url"] == self.url
            and page.get("revision") == self.revision
            and page.get("form") == self.form
            and page.get("controls") == self.expected
        )
