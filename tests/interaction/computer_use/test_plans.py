"""A plan saves model turns, not browser steps or verification."""

import asyncio
from copy import deepcopy

import pytest

from app.interaction.computer_use import agent
from app.interaction.computer_use.actions import step_tool
from app.interaction.computer_use.plans import can_plan, plan_tool

from .test_automatic import shop
from .test_preview import Script, tool
from .test_public_search import FORM, in_browser
from .test_recovery import GOAL, URL, exercise, page
from .test_widgets import chromium

FILL = dict(action="fill", index=0, value="연필")
SORT = dict(action="select", index=2, value="낮은 가격순")
CHECK = dict(action="check", index=3, value="on")
SUBMIT = dict(action="click", index=1)


def initial():
    view = shop(state="ready", revision=1)
    view["controls"][0].update(filled=False, action="fill")
    view["controls"][1].pop("action")
    return view


def edited():
    return shop(revision=2, form_continues=True)


def plan(*steps):
    return tool("NextPlan", actions=list(steps))


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [FILL, SORT, CHECK, SUBMIT],
        [FILL, CHECK, CHECK],
        [FILL, dict(action="wait")],
        [SORT, FILL],
        [FILL, SORT, {**CHECK, "value": "yes"}],
        [FILL, {**SORT, "value": "없는 선택지"}],
        [FILL, SUBMIT],
        [FILL, dict(action="done")],
        [dict(action="scroll")],  # at_end excludes scroll from this observation's schema
        [{**FILL, "value": "지시하지 않은 단어"}, CHECK],
        [FILL, {**CHECK, "index": False}],
    ],
)
def test_invalid_tail_rejects_the_entire_plan(steps):
    spare = plan(FILL)
    model = Script(plan(*steps), spare)
    planner = agent.Planner(lambda: model, GOAL)
    with pytest.raises(agent.StopBrowsing, match="invalid_action"):
        asyncio.run(planner.choose(initial(), [], "open"))
    assert planner.pending is None and planner.calls == 1
    assert model.replies == [spare]


@pytest.mark.parametrize(
    "reply",
    [
        plan(SUBMIT, SORT),
        plan(SORT, CHECK, {**SUBMIT, "index": 0}),
        tool("NextStep", **SORT),
        tool("NextPlan", **SORT),
        plan(SORT, CHECK).model_copy(update={"response_metadata": {"status": "incomplete"}}),
    ],
    ids=["early-submit", "invalid-tail", "wrong-tool", "wrong-schema", "truncated"],
)
def test_invalid_plan_stops_before_any_edit_or_second_request(reply):
    spare = plan(SORT)
    model = Script(reply, spare)
    result, actions, _ = exercise([edited(), page(controls=[])], model=model)
    assert result["reason"] == "invalid_action"
    assert actions == [{"action": "open", "url": URL}]
    assert model.replies == [spare]


def test_already_checked_values_are_skipped_before_the_final_submit():
    view = edited()
    view["controls"][3]["checked"] = True
    planner = agent.Planner(lambda: Script(plan(CHECK, SORT, SUBMIT)), GOAL)
    assert asyncio.run(planner.choose(view, [], "fill")) == dict(**SORT, revision=2)
    next_view = deepcopy(view)
    next_view["revision"] += 1
    next_view["controls"][2]["selected"] = SORT["value"]
    assert planner.resume(next_view) == dict(**SUBMIT, revision=3)
    assert planner.pending is None


def test_repeated_first_action_leaves_no_pending_plan():
    spare = plan(SORT)
    model = Script(plan(FILL, SORT), spare)
    planner = agent.Planner(lambda: model, GOAL)
    with pytest.raises(agent.StopBrowsing, match="invalid_action"):
        asyncio.run(planner.choose(initial(), [], "back", tried=[{"action": "fill"}]))
    assert planner.pending is None and planner.resume(edited()) is None
    assert planner.calls == 1 and model.replies == [spare]


@pytest.mark.parametrize("change", ["revision", "option", "unchanged"])
def test_plan_is_bound_to_the_observation_while_awaiting_a_reply(change):
    view = initial()

    class ObservingModel(Script):
        async def ainvoke(self, messages):
            if change == "revision":
                view["revision"] += 1
            elif change == "option":
                # Both proposed actions are still allowed, but the candidates have changed.
                view["controls"][2]["options"].append("최신순")
            return await super().ainvoke(messages)

    spare = plan(FILL)
    model = ObservingModel(plan(FILL, SORT), spare)
    planner = agent.Planner(lambda: model, GOAL)
    if change == "unchanged":
        assert asyncio.run(planner.choose(view, [], "open")) == {**FILL, "revision": 1}
        assert planner.resume(edited()) == {**SORT, "revision": 2}
    else:
        with pytest.raises(agent.StopBrowsing, match="invalid_action"):
            asyncio.run(planner.choose(view, [], "open"))
        assert planner.pending is None
    assert planner.calls == 1 and model.replies == [spare]


def test_only_a_new_observation_can_reopen_a_rejected_plan(monkeypatch):
    monkeypatch.setattr(agent, "MAX_BROWSER_MODEL_CALLS", 2)
    first = initial()
    second = dict(first, revision=2)
    model = Script(plan(FILL, FILL), plan(FILL), plan(SORT))
    planner = agent.Planner(lambda: model, GOAL)

    async def scenario():
        for view in (first, deepcopy(first)):
            with pytest.raises(agent.StopBrowsing, match="invalid_action"):
                await planner.choose(view, [], "open")
            assert planner.calls == 1 and len(model.replies) == 2
        assert await planner.choose(second, [], "open") == {**FILL, "revision": 2}
        with pytest.raises(agent.StopBrowsing, match="model_limit"):
            await planner.choose(dict(edited(), revision=3), [], "fill")
        assert planner.calls == 2 and len(model.replies) == 1

    asyncio.run(scenario())
    first_binding, _, second_binding, _ = model.calls
    for binding, view in ((first_binding, first), (second_binding, second)):
        assert binding == ([plan_tool(view)], {"tool_choice": "NextPlan"})


def test_no_plan_for_dynamic_or_unrelated_controls():
    view = initial()
    assert can_plan(view)
    view["controls"][0]["dynamic"] = True
    assert not can_plan(view)
    view = initial()
    view["controls"].append(dict(name="달력", role="button", action="view"))
    assert not can_plan(view)
    assert not can_plan(shop(form={}))
    assert not can_plan(shop(state="stale"))


@pytest.mark.parametrize(
    "change",
    [
        {"revision": 5},
        {"state": "stale"},
        {"state": "loading"},
        {"form_continues": False},
        {"url": URL + "new"},
        {"form": {}},
        {"controls": list(reversed(edited()["controls"]))},
    ],
)
def test_mismatch_discards_every_remaining_step(change):
    planner = agent.Planner(lambda: Script(plan(FILL, SORT, CHECK)), GOAL)
    assert asyncio.run(planner.choose(initial(), [], "open")) == dict(**FILL, revision=1)
    assert planner.resume({**edited(), **change}) is None
    assert planner.resume(edited()) is None
    assert planner.calls == 1


def test_interrupted_plan_requests_a_fresh_decision_instead_of_submitting():
    first = dict(edited(), revision=1)
    changed = deepcopy(first)
    changed["revision"] += 1
    changed["form_continues"] = False
    changed["controls"][2]["selected"] = SORT["value"]
    model = Script(plan(SORT, CHECK, SUBMIT), tool("NextStep", action="wait"))
    _, actions, _ = exercise([first, changed, {"error": "site_blocked"}], model=model)
    assert [a["action"] for a in actions] == ["open", "select", "wait"]
    plan_binding, _, step_binding, _ = model.calls
    assert plan_binding == ([plan_tool(first)], {"tool_choice": "NextPlan"})
    assert step_binding == ([step_tool(changed)], {"tool_choice": "NextStep"})
    assert not model.replies


def test_one_decision_charged_once_but_every_action_spends_a_step(monkeypatch):
    # Use a form whose filters are not deterministic for this request.
    first = edited()
    second = deepcopy(first)
    second["controls"][2]["selected"] = SORT["value"]
    third = deepcopy(second)
    third["controls"][3]["checked"] = True
    final = page(controls=[], text="450원")
    model = Script(plan(SORT, CHECK, SUBMIT))
    monkeypatch.setattr(agent, "MAX_BROWSER_MODEL_CALLS", 1)
    result, actions, updates = exercise([first, second, third, final], model=model)
    assert [a["action"] for a in actions] == ["open", "select", "check", "click"]
    assert [a.get("revision") for a in actions] == [None, 1, 2, 3]
    assert len(model.calls) == 2 and result["status"] == "observed"
    assert len(updates) == 6  # opening, four observations, final result
    monkeypatch.setattr(agent, "MAX_BROWSER_STEPS", 2)
    result, actions, _ = exercise([first, second, final], model=Script(plan(SORT, CHECK, SUBMIT)))
    assert len(actions) == 2 and result["reason"] == "step_limit"


@chromium
def test_replacement_popup_and_unexpected_check_cancel_the_plan():
    async def scenario(page, open_shop):
        for change in (
            "f.sort.replaceWith(f.sort.cloneNode(true))",
            "f.stock.checked=true",
            'document.querySelector("dialog").showModal()',
        ):
            html = (
                FORM
                + """<dialog>옵션 안내</dialog><script>
              const f=document.forms[0].elements;
              f.q.oninput=()=>{"""
                + change
                + """}
            </script>"""
            )
            browser, first = await open_shop(html)
            planner = agent.Planner(lambda: Script(plan(FILL, SORT, CHECK)), GOAL)
            command = await planner.choose(first, [], "open")
            observation = await browser.step(command)
            assert planner.resume(observation) is None
            assert await page.locator("select").input_value() == "기본"

    asyncio.run(in_browser(scenario))
