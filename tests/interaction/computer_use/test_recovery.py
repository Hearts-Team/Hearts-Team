"""Exercise error and retry paths without a browser or an AWS account."""

import asyncio
import json
import tempfile
from pathlib import Path

import pytest

from app.interaction.computer_use import agent
from app.interaction.computer_use.actions import NextStep, explicit_filter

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


def exercise(responses, *choices):
    actions = []
    updates = []
    model = Script(*(tool("NextStep", **choice) for choice in choices))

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


def test_query_requires_the_requested_host_and_search_intent():
    choice = NextStep(action="fill", index=0, value="연필")
    for goal in ("연필 검색", "https://shop.example.invalid.other/ 연필 검색", URL + " 연필 요약"):
        with pytest.raises(ValueError):
            choice.command(page(), goal)


def test_automatic_filter_needs_an_unambiguous_positive_label():
    editing = page("editing", controls=[{**FORM[0], "filled": True}, *FORM[1:]])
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
        planner = agent.Planner(lambda: Script(reply), GOAL)
        with pytest.raises(agent.StopBrowsing, match="invalid_action"):
            asyncio.run(planner.choose(page(), [], "open"))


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


def test_worker_queue_timeout_and_refusal_are_distinct(monkeypatch):
    refused, *_ = exercise([{"error": "site_blocked"}])
    assert refused["status"] == "failed" and refused["reason"] == "site_blocked"
    monkeypatch.setattr(agent, "BROWSER_TIMEOUT", 0.2)
    queue, *_ = exercise(["queue"])
    assert queue["reason"] == "worker_busy"
