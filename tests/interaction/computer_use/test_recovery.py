"""Exercise recovery and single-send decisions without a browser or an AWS account."""

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError

from app.core import gateway, llm
from app.core.usage import UsageTracker, using
from app.interaction.computer_use import agent
from app.interaction.computer_use.actions import NextStep, explicit_filter
from app.interaction.computer_use.verification import Evidence, StopBrowsing
from tests.runtime import openai_helpers
from tests.runtime.test_bedrock import aws_client as aws_client
from tests.runtime.test_bedrock import response as bedrock_response

from .test_preview import Script, assert_browser_cost, task, tool
from .test_preview import browser_budget as browser_budget
from .test_preview import browser_http as browser_http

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


def exercise(responses, *choices, model=None, target=URL):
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
            ).ainvoke({"target": target})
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


@pytest.mark.parametrize(
    "problem",
    ["multiple", "invalid", "name", "id", "missing", "truncated", "incomplete", "in_progress"],
)
def test_incomplete_or_invalid_step_is_never_dispatched_or_reasked(problem):
    reply = tool("NextStep", action="fill", index=0, value="연필")
    if problem == "multiple":
        reply.tool_calls.extend(tool("NextStep", action="click", index=1).tool_calls)
    elif problem == "invalid":
        reply.invalid_tool_calls.append({"name": "NextStep", "args": "{", "id": "bad"})
    elif problem == "name":
        reply.tool_calls[0]["name"] = "NextPlan"
    elif problem == "id":
        reply.tool_calls[0]["id"] = ""
    elif problem == "missing":
        reply.response_metadata.clear()
    elif problem == "truncated":
        reply.response_metadata["stopReason"] = "max_tokens"
    else:
        reply.response_metadata = {"status": problem}
    model = Script(reply, tool("NextStep", action="done"))
    result, actions, _ = exercise([page(), page("editing")], model=model)
    assert result["reason"] == "invalid_action" and result["status"] == "partial"
    assert actions == [{"action": "open", "url": URL}] and len(model.replies) == 1


@pytest.mark.parametrize(
    "answer, status, reason", [("", "partial", "not_found"), ("연필 450원", "observed", None)]
)
def test_finishing_without_an_answer_is_not_a_success(answer, status, reason):
    result, actions, _ = exercise([page(text="연필 450원")], {"action": "done", "answer": answer})
    assert [a["action"] for a in actions] == ["open"]
    assert result["status"] == status and result.get("reason") == reason
    assert result["pages"][0]["text"] == "연필 450원"


@pytest.mark.parametrize(
    "invalid",
    [
        {"action": "fill", "index": 0, "value": "요청에 없는 말"},
        {"action": "follow", "index": 31},
        {"action": "click", "index": 0},
    ],
)
def test_rejected_choice_cannot_be_reasked_on_the_same_observation(invalid):
    script = Script(tool("NextStep", **invalid), tool("NextStep", action="done"))
    planner = agent.Planner(lambda: script, GOAL)
    screen = dict(page(), revision=1)
    for _ in range(2):
        with pytest.raises(StopBrowsing, match="invalid_action"):
            asyncio.run(planner.choose(screen, [], "open"))
    assert planner.calls == 1 and len(script.replies) == 1
    changed = dict(screen, revision=2, text="연필 450원")
    assert asyncio.run(planner.choose(changed, [], "wait"))["action"] == "done"
    assert planner.calls == 2 and not script.replies


def test_repeated_search_stops_without_a_second_proposal():
    fill = {"action": "fill", "index": 0, "value": "연필"}
    script = Script(tool("NextStep", **fill), tool("NextStep", action="done"))
    planner = agent.Planner(lambda: script, GOAL)
    with pytest.raises(StopBrowsing, match="invalid_action"):
        asyncio.run(planner.choose(page(), [], "back", tried=[{"action": "fill"}]))
    assert planner.calls == 1 and len(script.replies) == 1


def test_invalid_submit_cannot_retry_or_return_the_unfiltered_page():
    model = Script(
        tool("NextStep", action="fill", index=0, value="연필"),
        tool("NextStep", action="click", index=0),
        tool("NextStep", action="click", index=1),
    )
    result, actions, _ = exercise([page(), page("editing"), page(controls=[])], model=model)
    assert [a["action"] for a in actions] == ["open", "fill"] and len(model.replies) == 1
    assert result["status"] == "failed" and result["reason"] == "invalid_action"
    assert not result["pages"]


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
    model = Script(
        tool("NextStep", action="fill", index=0, value="연필"),
        tool("NextStep", action="fill", index=2, value="연필"),
        ClientError({"Error": {"Code": "ValidationException"}}, "Converse"),
    )
    result, actions, _ = exercise(
        [page(), page("stale", controls=FORM[::-1]), page("editing")],
        model=model,
    )
    assert [a.get("revision") for a in actions] == [None, 1, 2]
    assert actions[-1]["index"] == 2 and not model.replies
    assert result["status"] == "failed"
    assert not result["pages"] and result["reason"] == "model_error"


def test_unrequested_deep_link_reaches_the_worker_only_as_the_site_home():
    result, actions, _ = exercise(
        [page(text="450원", controls=[])],
        {"action": "done"},
        target=URL + "not-requested?memo=private",
    )
    assert actions[0] == {"action": "open", "url": URL}
    assert "not-requested" not in str(actions) and "private" not in str(actions)
    assert result["pages"][0]["text"] == "450원"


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
    repeated, actions, _ = exercise([results, broken, results, answer], first, first)
    assert repeated["reason"] == "invalid_action"
    assert len(actions) == 3
    blocked, actions, _ = exercise([results, {"error": "site_blocked"}, results], first)
    assert blocked["reason"] == "site_blocked" and len(actions) == 2


def test_same_scroll_can_change_course_but_cannot_spin():
    screen = dict(page(controls=[]), at_end=False, links=["다음"])
    scroll = {"action": "scroll"}
    ok, actions, _ = exercise(
        [screen, screen, page(controls=[], text="found")], scroll, {"action": "follow", "index": 0}
    )
    assert ok["status"] == "observed"
    assert [a["action"] for a in actions] == ["open", "scroll", "follow"]
    failed, actions, _ = exercise([screen, screen, screen], scroll, scroll)
    assert failed["reason"] == "invalid_action" and len(actions) == 2


def test_broken_link_stays_blocked_after_results_move_and_no_false_success():
    results = dict(page(controls=[]), links=["오류", "다른 링크"])
    reordered = dict(results, links=["다른 링크", "오류"])
    responses = [results, {"error": "http_error"}, reordered]
    first = {"action": "follow", "index": 0}
    again = {"action": "follow", "index": 1}
    failed, actions, _ = exercise(responses, first, again)
    assert failed["reason"] == "invalid_action" and len(actions) == 3
    partial, _, _ = exercise(responses, first, {"action": "done"})
    assert partial["status"] == "partial" and partial["reason"] == "http_error"


def test_browser_queue_timeout_stops_the_first_decision():
    model = Script(agent.BedrockQueueTimeout())
    planner = agent.Planner(lambda: model, GOAL)
    with pytest.raises(agent.StopBrowsing, match="model_queue_timeout"):
        asyncio.run(planner.choose(page(), [], "open"))
    assert planner.calls == 1


@pytest.mark.parametrize("fault", ["incomplete", "in_progress", "refusal", "extra_tool"])
def test_completed_envelope_does_not_authorize_a_conflicting_call(browser_http, fault):
    model, sent, replies, path = browser_http
    choice = openai_helpers.call("NextStep", action="fill", index=0, value="연필")
    if fault == "extra_tool":
        search = {
            "type": "web_search_call",
            "id": "ws_1",
            "status": "completed",
            "action": {"type": "search", "query": "offline"},
        }
        replies.append(openai_helpers.response(search, choice))
    elif fault == "refusal":
        refused = openai_helpers.message("") | {
            "content": [{"type": "refusal", "refusal": "offline"}]
        }
        replies.append(openai_helpers.response(refused, choice))
    else:
        replies.append(openai_helpers.response(choice | {"status": fault}))
    result, actions, _ = exercise([page(), page("editing")], model=model)
    assert actions == [{"action": "open", "url": URL}]
    assert result["status"] == "partial" and result["reason"] == "invalid_action"
    assert len(sent) == 1 and not replies
    assert_browser_cost(path, 1, pending=False)


def test_bedrock_server_tool_alongside_a_valid_choice_blocks_both(aws_client, browser_budget):
    choice = {
        "toolUseId": "choice",
        "name": "NextStep",
        "input": {"action": "fill", "index": 0, "value": "연필"},
    }
    reply = bedrock_response({"toolUse": choice}, "tool_use")
    reply["output"]["message"]["content"].append(
        {"serverToolUse": {"toolUseId": "extra", "name": "search", "input": {}}}
    )
    converse = aws_client.return_value.converse
    converse.return_value = reply
    result, actions, _ = exercise(
        [page(), page("editing")], model=llm.create_bedrock_model(browser=True)
    )
    assert actions == [{"action": "open", "url": URL}]
    assert result["status"] == "partial" and result["reason"] == "invalid_action"
    assert converse.call_count == 1


def test_explicit_browser_client_and_default_routing_are_distinct(monkeypatch):
    monkeypatch.setenv("HEARTS_LLM_MODELS", '{"browser_plan":"openai"}')
    injected = Script(tool("NextStep", action="done"))
    routed = Script(tool("NextStep", action="done"))
    build = Mock(return_value=routed)
    monkeypatch.setattr(gateway, "build", build)
    screen = dict(page(), revision=1)
    explicit = agent.Planner(lambda: injected, GOAL)
    assert asyncio.run(explicit.choose(screen, [], "open")) == {"action": "done"}
    build.assert_not_called()
    assert not injected.replies
    default = agent.Planner(agent.build_browser_model, GOAL)
    assert asyncio.run(default.choose(screen, [], "open")) == {"action": "done"}
    build.assert_called_once()
    role, routes = build.call_args.args
    assert routes.overrides[role] == "openai" and not routed.replies


def test_stale_view_before_http_handoff_releases_the_reservation(browser_http, run_logs):
    model, sent, _, path = browser_http
    screen = dict(page(), revision=1)
    planner = agent.Planner(lambda: model, GOAL)
    tracker = UsageTracker()

    async def replace_page(request):
        screen["revision"] += 1

    model.root_async_client._client.event_hooks["request"].insert(0, replace_page)
    with using(tracker), pytest.raises(StopBrowsing, match="invalid_action"):
        asyncio.run(planner.choose(screen, [], "open"))
    assert screen["revision"] == 2 and not sent
    assert planner.pending is None and tracker.summary() is None
    (attempt,) = [event for event in run_logs() if event["stage"] == "llm"]
    assert attempt["attempt"] == attempt["cost_nano_usd"] == 0
    assert_browser_cost(path, 0, pending=False)


def test_one_pending_decision_per_session_and_no_late_choice_after_cancel():
    async def scenario():
        started = asyncio.Event()

        class Late(Script):
            async def ainvoke(self, messages):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return await super().ainvoke(messages)

        model = Late(tool("NextStep", action="click", index=1))
        planner = agent.Planner(lambda: model, GOAL)
        screen = dict(page(), revision=1)
        pending = asyncio.create_task(planner.choose(screen, [], "open"))
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(StopBrowsing, match="invalid_action"):
            await planner.choose(screen.copy(), [], "open")
        other = agent.Planner(lambda: Script(tool("NextStep", action="done")), GOAL)
        assert await other.choose(screen, [], "open") == {"action": "done"}
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(StopBrowsing, match="invalid_action"):
            await planner.choose(screen, [], "wait")
        assert planner.calls == 1 and planner.pending is None and len(model.calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", [False, True])
def test_prepared_command_can_only_reach_the_original_view_once(tmp_path, changed):
    async def scenario():
        model = Script(tool("NextStep", action="follow", index=0))
        driver = agent.BrowserDriver(
            agent.Planner(lambda: model, GOAL),
            task().model_copy(update={"goal": GOAL}),
            URL,
            lambda *_: None,
            tmp_path,
            1,
            max_steps=3,
            max_calls=2,
        )
        driver.action = {"action": "open", "url": URL}
        driver.page = dict(page(controls=[]), revision=1, links=["첫 링크"])
        driver.writer = Mock(drain=AsyncMock())
        driver.reader = Mock(readline=AsyncMock(return_value=b"{}"))
        assert await driver.plan_one() == "follow"
        if changed:
            driver.page["links"][0] = "바뀐 링크"
        else:
            await driver.act_one()
        with pytest.raises(StopBrowsing, match="stale"):
            await driver.act_one()
        assert driver.writer.write.call_count == int(not changed)
        assert driver.model_calls == 1

    asyncio.run(scenario())


def test_browser_budget_cut_after_sdk_preparation_prevents_send(
    browser_http, monkeypatch, run_logs
):
    model, sent, _, path = browser_http
    tracker = UsageTracker()
    prepared = []

    async def cut_budget(request):
        prepared.append(json.loads(request.content)["tool_choice"]["name"])
        monkeypatch.setenv("HEARTS_LLM_RUN_USD", "0")

    model.root_async_client._client.event_hooks["request"].insert(0, cut_budget)
    with using(tracker):
        result, actions, _ = exercise([page()], model=model)
    assert result["reason"] == "model_budget" and result["status"] == "partial"
    assert actions == [{"action": "open", "url": URL}]
    assert prepared == ["NextStep"] and not sent and tracker.summary() is None
    (attempt,) = [event for event in run_logs() if event["stage"] == "llm"]
    assert (attempt["status"], attempt["attempt"], attempt["cost_nano_usd"]) == ("deferred", 0, 0)
    assert_browser_cost(path, 0, pending=False)


@pytest.mark.parametrize(
    "status, reason",
    [(429, "model_busy"), (503, "model_busy"), ("timeout", "model_timeout"), (403, "model_denied")],
)
def test_openai_browser_outage_stops_after_one_send_without_repeating_action(
    browser_http, status, reason
):
    model, sent, replies, path = browser_http
    replies.append(
        "timeout" if status == "timeout" else {"status_code": status, "json": {"error": {}}}
    )
    tracker = UsageTracker()
    with using(tracker):
        result, actions, _ = exercise([page(text="found"), page("editing")], model=model)
    assert result["status"] == "partial" and result["reason"] == reason
    assert [entry["text"] for entry in result["pages"]] == ["found"]
    assert actions == [{"action": "open", "url": URL}]
    (request,) = sent
    assert request["tools"][0]["name"] == request["tool_choice"]["name"] == "NextStep"
    summary = tracker.summary()
    assert summary.total_requests == summary.browser_calls == 1
    assert summary.agent_calls == summary.retries == 0
    assert summary.input_tokens is summary.output_tokens is summary.estimated_cost_usd is None
    assert_browser_cost(path, 0, pending=True)


def test_bedrock_failure_consumes_one_decision_and_preserves_the_total_limit():
    async def scenario():
        busy = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
        denied = ClientError({"Error": {"Code": "AccessDeniedException"}}, "Converse")
        model = Script(denied, busy, tool("NextStep", action="done"))
        planner = agent.Planner(lambda: model, GOAL)
        planner.calls = agent.MAX_BROWSER_MODEL_CALLS - 2
        with pytest.raises(agent.StopBrowsing, match="model_denied"):
            await planner.choose(dict(page(), revision=1), [], "open")
        assert planner.calls == agent.MAX_BROWSER_MODEL_CALLS - 1 and len(model.replies) == 2
        with pytest.raises(agent.StopBrowsing, match="model_busy"):
            await planner.choose(dict(page(), revision=2), [], "wait")
        with pytest.raises(agent.StopBrowsing, match="model_limit"):
            await planner.choose(dict(page(), revision=3), [], "wait")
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
