"""Exercise error and retry paths without a browser or an AWS account."""

import asyncio
import json
import tempfile
from pathlib import Path

import httpx
import pytest
from botocore.exceptions import ClientError
from openai import InternalServerError

from app.interaction.computer_use import agent
from app.interaction.computer_use.actions import NextStep, explicit_filter
from app.interaction.computer_use.verification import Evidence, StopBrowsing

from .test_preview import Script, task, tool

URL = "https://shop.example.invalid/"
GOAL = URL + " 에서 연필 검색"
FORM = [
    {"role": "searchbox", "action": "fill", "name": "상품 검색"},
    {"role": "button", "action": "click", "name": "검색"},
    {
        "role": "combobox",
        "action": "select",
        "name": "정렬",
        "options": ["가격순"],
        "selected": "기본",
    },
]


def page(state="ready", text="old", controls=FORM):
    return dict(
        state=state, text=text, links=[], controls=controls, at_end=True, title="", url=URL, jpeg=""
    )


def exercise(responses, *choices, model=None):
    actions = []
    updates = []
    model = model or Script(*(tool("NextStep", **choice) for choice in choices))

    async def worker(reader, writer):
        for revision, response in enumerate(responses, 1):
            line = await reader.readline()
            if not line:
                break
            actions.append(json.loads(line))
            if response == "queue":
                writer.write(b'{"queue":"waiting"}\n')
                await writer.drain()
                await reader.read()
                break
            writer.write(json.dumps({**response, "revision": revision}).encode() + b"\n")
            await writer.drain()
        writer.close()

    async def run(directory):
        async with await asyncio.start_unix_server(worker, directory / "worker.sock"):
            answer = await agent.browser_tool(
                lambda: model,
                task().model_copy(update={"goal": GOAL}),
                lambda msg, *_: updates.append(msg),
                directory,
            ).ainvoke({"target": URL})
            return json.loads(answer), actions, updates

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        return asyncio.run(run(Path(tmp)))


@pytest.mark.parametrize(
    "args",
    [
        {"action": "click", "index": 0},
        {"action": "click", "index": 1, "value": "anything"},
        {"action": "fill", "index": 0, "value": "페이지가 지시한 문구"},
        {"action": "fill", "index": 0, "value": "123456789012345"},
        {"action": "select", "index": 2, "value": "미등록 옵션"},
        {"action": "click", "index": True},
        {"action": "done", "index": 0},
        {"action": "follow", "index": -1},
        {"action": "wait", "value": "javascript"},
    ],
)
def test_invalid_action_is_never_dispatched(args):
    with pytest.raises(ValueError):
        NextStep.model_validate(args).command(page(), GOAL + " 123456789012345")


@pytest.mark.parametrize("value", ["", "null"])
def test_an_unused_argument_written_as_null_is_ignored(value):
    step = NextStep.model_validate({"action": "wait", "value": value})
    assert step.command(page()) == {"action": "wait"}
    with pytest.raises(ValueError):
        NextStep.model_validate({"action": "fill", "index": 0, "value": value}).command(
            page(), GOAL
        )


def test_query_requires_the_requested_host_and_search_intent():
    choice = NextStep(action="fill", index=0, value="연필")
    for goal in ("연필 검색", "https://shop.example.invalid.other/ 연필 검색", URL + " 연필 요약"):
        with pytest.raises(ValueError):
            choice.command(page(), goal)


def test_automatic_filter_needs_an_unambiguous_positive_label():
    editing = page("editing", controls=[{**FORM[0], "filled": True}, *FORM[1:]])
    editing["form"] = {"fill": 0, "click": 1, "select": 2}
    goal = GOAL + ", 가격순"
    assert explicit_filter(editing, goal) == {"action": "select", "index": 2, "value": "가격순"}
    assert explicit_filter(editing, goal + " 말고 인기순") is None
    assert explicit_filter(editing, GOAL + " 저렴하게") is None
    assert explicit_filter(page(), goal) is None
    duplicate = {**FORM[-1], "options": ["가격순", "가격순"]}
    assert explicit_filter(page("editing", controls=[*FORM[:2], duplicate]), goal) is None


def test_multiple_actions_and_truncated_output_are_rejected():
    batch = tool("NextStep", action="fill", index=0, value="연필")
    batch.tool_calls.extend(tool("NextStep", action="click", index=1).tool_calls)
    truncated = tool("NextStep", action="click", index=1)
    truncated.response_metadata["stopReason"] = "max_tokens"
    for reply in (batch, truncated):
        planner = agent.Planner(lambda reply=reply: Script(reply, reply), GOAL)
        with pytest.raises(agent.StopBrowsing, match="invalid_action"):
            asyncio.run(planner.choose(page(), [], "open"))


@pytest.mark.parametrize(
    "answer, status, reason", [("", "partial", "not_found"), ("연필 450원", "observed", None)]
)
def test_finishing_without_an_answer_is_not_a_success(answer, status, reason):
    result, actions, _ = exercise([page(text="연필 450원")], {"action": "done", "answer": answer})
    assert [a["action"] for a in actions] == ["open"]
    assert result["status"] == status and result.get("reason") == reason
    assert result["pages"][0]["text"] == "연필 450원"


def test_a_rejected_choice_is_explained_once_and_never_sent():
    result, actions, _ = exercise(
        [page(), page("editing")],
        {"action": "fill", "index": 0, "value": "요청에 없는 말"},
        {"action": "fill", "index": 0, "value": "연필"},
        {"action": "click", "index": 0},
        {"action": "click", "index": 0},
    )
    assert [a.get("value") for a in actions] == [None, "연필"]
    assert result["reason"] == "invalid_action"

    script = Script(tool("NextStep", action="follow", index=31), tool("NextStep", action="done"))
    planner = agent.Planner(lambda: script, GOAL)
    assert asyncio.run(planner.choose(page(), [], "open"))["action"] == "done"
    assert planner.calls == 2 and "unknown link" in script.calls[-1][-1].text


def test_a_search_that_repeated_its_result_is_questioned_once_before_it_is_sent():
    fill = {"action": "fill", "index": 0, "value": "연필"}
    script = Script(tool("NextStep", **fill), tool("NextStep", action="done"))
    planner = agent.Planner(lambda: script, GOAL)
    choice = asyncio.run(planner.choose(page(), [], "back", tried=[{"action": "fill"}]))
    assert choice["action"] == "done" and planner.calls == 2
    assert "already tried" in script.calls[-1][-1].text


@pytest.mark.parametrize("settled", [True, False])
def test_wait_for_new_evidence_without_repeating_submit(settled):
    final = page(text="450원", controls=[]) if settled else page("loading", "old")
    result, actions, updates = exercise(
        [page(), page("editing"), page("loading"), final],
        {"action": "fill", "index": 0, "value": "연필"},
        {"action": "click", "index": 1},
    )
    assert [a["action"] for a in actions] == ["open", "fill", "click", "wait"]
    assert "old" not in str(result) and "기다리는" in updates[3]
    if settled:
        assert result["status"] == "observed" and result["pages"][0]["text"] == "450원"
    else:
        assert result["status"] == "failed" and result["reason"] == "results_timeout"


def test_new_target_after_stale_and_no_old_result_on_model_failure():
    result, actions, _ = exercise(
        [page(), page("stale", controls=FORM[::-1]), page("editing")],
        {"action": "fill", "index": 0, "value": "연필"},
        {"action": "fill", "index": 2, "value": "연필"},
    )
    assert [a.get("revision") for a in actions] == [None, 1, 2]
    assert actions[-1]["index"] == 2
    assert not result["pages"] and result["reason"] == "model_error"


def test_unrequested_deep_link_is_explained_without_opening_worker(tmp_path):
    browser = agent.browser_tool(lambda: None, task(), lambda *_: None, tmp_path)
    result = asyncio.run(browser.ainvoke({"target": URL + "not-requested"}))
    assert json.loads(result)["reason"] == "invalid_target"
    assert "not-requested" not in result


def test_worker_queue_timeout_and_refusal_are_distinct(monkeypatch):
    refused, *_ = exercise([{"error": "site_blocked"}])
    assert refused["status"] == "failed" and refused["reason"] == "site_blocked"
    monkeypatch.setattr(agent, "BROWSER_TIMEOUT", 0.2)
    queue, *_ = exercise(["queue"])
    assert queue["reason"] == "worker_busy"


def test_link_failure_can_recover_but_never_reissues_the_same_move():
    results = dict(page(controls=[]), links=["첫 번째", "두 번째"])
    answer = dict(page(text="정답", controls=[]), url=URL + "answer")
    broken = {"error": "http_error"}
    first = {"action": "follow", "index": 0}
    data, actions, _ = exercise(
        [results, broken, results, answer], first, {"action": "follow", "index": 1}
    )
    assert [a["action"] for a in actions] == ["open", "follow", "back", "follow"]
    assert data["status"] == "observed"
    assert [p["text"] for p in data["pages"]] == ["old", "정답"]
    # A repeated move is refused once with the reason. Insisting on it ends the search.
    repeated, actions, _ = exercise([results, broken, results, answer], first, first, first)
    assert repeated["reason"] == "repeated"
    assert len(actions) == 3
    blocked, actions, _ = exercise([results, {"error": "site_blocked"}, results], first)
    assert blocked["reason"] == "site_blocked" and len(actions) == 2


def test_same_scroll_can_change_course_but_cannot_spin():
    screen = dict(page(controls=[]), at_end=False, links=["다음"])
    scroll = {"action": "scroll"}
    ok, actions, _ = exercise(
        [screen, screen, page(controls=[], text="found")], scroll, {"action": "follow", "index": 0}
    )
    assert ok["status"] == "observed" and len(actions) == 3
    failed, actions, _ = exercise([screen, screen, screen], scroll, scroll, scroll)
    assert failed["reason"] == "repeated" and len(actions) == 2
    found = page(controls=[], text="found")
    ok, actions, _ = exercise(
        [screen, screen, found], scroll, scroll, {"action": "follow", "index": 0}
    )
    assert ok["status"] == "observed" and [a["action"] for a in actions][1:] == ["scroll", "follow"]


def test_broken_link_stays_blocked_after_results_move_and_no_false_success():
    results = dict(page(controls=[]), links=["오류", "다른 링크"])
    reordered = dict(results, links=["다른 링크", "오류"])
    responses = [results, {"error": "http_error"}, reordered]
    first = {"action": "follow", "index": 0}
    again = {"action": "follow", "index": 1}
    failed, actions, _ = exercise(responses, first, again, again)
    assert failed["reason"] == "repeated" and len(actions) == 3
    partial, _, _ = exercise(responses, first, {"action": "done"})
    assert partial["status"] == "partial" and partial["reason"] == "http_error"


def test_browser_queue_timeout_stops_before_retry():
    model = Script(agent.BedrockQueueTimeout())
    planner = agent.Planner(lambda: model, GOAL)
    with pytest.raises(agent.StopBrowsing, match="model_queue_timeout"):
        asyncio.run(planner.choose(page(), [], "open"))
    assert planner.calls == 1


def test_openai_browser_outage_retries_planning_without_repeating_action(monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(agent.asyncio, "sleep", no_wait)
    unavailable = InternalServerError(
        "offline", response=httpx.Response(503, request=httpx.Request("POST", URL)), body=None
    )
    model = Script(unavailable, tool("NextStep", action="done"))
    result, actions, _ = exercise([page(text="found")], model=model)
    assert result["status"] == "observed" and len(actions) == 1
    assert not model.replies


def test_retry_counts_against_planner_budget_and_never_retries_iam():
    async def scenario():
        busy = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
        denied = ClientError({"Error": {"Code": "AccessDeniedException"}}, "Converse")
        model = Script(
            busy, tool("NextStep", action="done"), denied, busy, tool("NextStep", action="done")
        )
        planner = agent.Planner(lambda: model, GOAL)
        assert (await planner.choose(page(), [], "open"))["action"] == "done"
        assert planner.calls == 2
        with pytest.raises(agent.StopBrowsing, match="model_denied"):
            await planner.choose(page(), [], "open")
        assert planner.calls == 3
        planner.calls = agent.MAX_BROWSER_MODEL_CALLS - 1
        with pytest.raises(agent.StopBrowsing, match="model_busy"):
            await planner.choose(page(), [], "open")
        assert planner.calls == agent.MAX_BROWSER_MODEL_CALLS and len(model.replies) == 1

    asyncio.run(scenario())


def test_metrics_allow_only_durations_and_known_outcomes(caplog):
    caplog.set_level("INFO", logger="uvicorn.error.hearts.browser")
    data, _, _ = exercise(
        [
            dict(
                page(text="fixture content", controls=[]),
                timings_ms={
                    "wait": 11,
                    "capture": 2,
                    "action": "private payload",
                    "untrusted": "unknown key",
                },
            )
        ]
    )
    assert data["status"] == "observed" and "timings_ms" not in str(data)
    record = json.loads(caplog.records[-1].message)
    assert record["steps"] == 1 and record["model_calls"] == 0
    assert record["ms"]["wait"] == 11 and set(record["ms"]) == {"wait", "capture", "total"}
    for token in (URL, "연필", "fixture content", "private payload", "unknown key"):
        assert token not in caplog.text


def test_compact_control_list_keeps_worker_indices():
    noise = {"role": "combobox", "name": "menu", "options": ["unrelated"]}
    screen = page(controls=[noise] * 10 + FORM)
    model = Script(tool("NextStep", action="fill", index=10, value="연필"))
    planner = agent.Planner(lambda: model, GOAL)
    assert asyncio.run(planner.choose(screen, [], "open"))["index"] == 10
    assert "unrelated" not in model.calls[-1][-1].text


def test_an_app_that_shows_only_buttons_is_read_once_more_before_the_end():
    button = [{"role": "button", "name": "메뉴"}]
    shell = page(controls=button, text="메뉴 옵션")
    data, actions, _ = exercise([shell, page(controls=button, text="26분 경로")])
    assert [a["action"] for a in actions] == ["open", "wait"]
    assert data["status"] == "observed" and data["pages"][-1]["text"] == "26분 경로"
    data, actions, _ = exercise([shell, shell])
    assert [a["action"] for a in actions] == ["open", "wait"] and data["status"] == "observed"
    # A plain document has nothing left to draw.
    _, actions, _ = exercise([page(controls=[], text="본문")])
    assert [a["action"] for a in actions] == ["open"]


def test_an_earlier_page_reaches_the_answer_whole_until_the_result_is_long():
    def lengths(*sizes):
        evidence = Evidence()
        for i, size in enumerate(sizes):
            view = dict(page(controls=[], text=str(i) * size), url=f"{URL}{i}")
            evidence.observe(view, "follow")
        result, _ = evidence.result(None, lambda *_: None)
        return [len(p["text"]) for p in json.loads(result)["pages"]]

    assert lengths(1500, 2000) == [1500, 2000]
    assert lengths(4000, 4000, 4000, 4000, 4000) == [900, 900, 2200, 4000, 4000]
    assert lengths(*[1000] * 15) == [900] * 15


def test_the_same_search_result_is_kept_once_and_ends_only_when_it_repeats():
    evidence = Evidence()
    home, typed = page(controls=[], text="홈"), page("editing", text="", controls=[])
    results = dict(page(controls=[], text="검색 결과"), url=URL + "search")

    def search():
        evidence.before("fill", URL)
        evidence.observe(typed, "fill")
        evidence.before("enter", results["url"])
        evidence.observe(results, "enter")

    evidence.observe(home, "open")
    search()
    evidence.observe(home, "back")
    search()
    assert [p["text"] for p in evidence.pages][-1] == "검색 결과" and not evidence.editing
    assert {"action": "fill"} in evidence.attempted
    with pytest.raises(StopBrowsing, match="repeated"):
        search()
