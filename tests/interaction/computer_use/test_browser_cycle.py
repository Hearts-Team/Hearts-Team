"""One phone-shaped API request, real Chromium and synthetic Bedrock replies. No network."""

import asyncio
import json
from uuid import uuid4

import pytest
from botocore.awsrequest import AWSResponse

from app.interaction.computer_use import agent, transport
from app.runtime.runs import Run
from tests.runtime import conftest as runtime
from tests.runtime import test_bedrock as bedrock
from tests.runtime.api_helpers import issue, shared_client, stream_result

from .test_link_replay import DOCUMENTS, GOAL, MISSING, ORIGINAL, REORDERED, TARGET, URL
from .test_preview import Script, task, tool
from .test_public_search import synthetic_worker

# Reuse the authenticated app and the unsigned SDK from the Runtime tests.
_keys_template = runtime._keys_template
_reuse_schema = runtime._reuse_schema
engine = runtime.engine
proxy = runtime.proxy
aws_client = bedrock.aws_client
sdk_session = bedrock.sdk_session
sdk_client = bedrock.sdk_client


def submit(proxy, body):
    with shared_client(proxy) as client:
        headers = {"X-API-Key": issue(client)["api_key"]}
        config = client.get("/api/config", headers=headers).raise_for_status().json()
        assert "browser_use" in {t["name"] for t in config["tools"]}
        start = client.post("/api/runs", headers=headers, json=body).raise_for_status()
        assert start.status_code == 202
        run_id = start.json()["run_id"]
        path = f"/api/runs/{run_id}"
        stream = client.get(path + "/events", headers=headers).raise_for_status().text
        result = stream_result(stream)
        assert result["run_id"] == run_id and result["status"] == "completed"
        events = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]
        (tool,) = (e for e in events if e.get("event_type") == "tool_completed")
        assert tool["run_id"] == run_id and tool["tool_name"] == "browser_use"
        return run_id, tool, result


def tool_use(name, **args):
    return {"toolUse": {"toolUseId": name, "name": name, "input": args}}


@pytest.mark.chromium
@pytest.mark.usefixtures("engine")
@pytest.mark.parametrize(
    "case, index, expected",
    [
        (ORIGINAL, 0, "wrong_link"),
        (ORIGINAL, 1, "target"),
        (REORDERED, 1, "wrong_link"),
        (MISSING, 2, "invalid_action"),
    ],
    ids=["replay-first-choice", "target", "wrong-after-reorder", "rejected-before-execution"],
)
def test_browser_decision_cycle(monkeypatch, proxy, sdk_client, run_logs, case, index, expected):
    # Read each preview while the run still owns it. Polling after completion loses the image.
    previews = []
    report = Run._browser_progress

    def observe(run, progress, jpeg, url):
        report(run, progress, jpeg, url)
        if jpeg:
            view = run.view(after=len(previews))
            assert view.jpeg == jpeg and jpeg.startswith("/9j/")
            assert run.view(after=view.frame).jpeg is None
            previews.append((str(view.run_id), view.frame))

    monkeypatch.setattr(Run, "_browser_progress", observe)
    # Offer both tools but never contact a search provider or an external model.
    for name in ("RUNTIME_DATABASE_URL", "HEARTS_LLM_MODELS", "HEARTS_MEMORY", "TAVILY_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HEARTS_MAIN_MODEL", "nova")
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", "exa")
    monkeypatch.setenv("EXA_API_KEY", "fixture-only")
    body = {"request_id": str(uuid4()), "message": GOAL}
    replies = iter(
        [
            tool_use("browser_use", target=URL),
            tool_use("PageCheck", checks=[], complete=False),
            tool_use("NextStep", action="follow", index=index),
            {"text": "합성 응답"},  # The answer itself is not evidence.
        ]
    )
    calls = []

    def capture(params, **kwargs):
        request = json.loads(params["body"])
        reply = next(replies)
        calls.append((request, reply))
        reason = "tool_use" if "toolUse" in reply else "end_turn"
        return AWSResponse(params["url"], 200, {}, None), bedrock.response(reply, reason)

    sdk_client.meta.events.register("before-call.bedrock-runtime.Converse", capture)

    async def scenario():
        pages = {URL: case.html(), **{URL + p[1:]: case.html(p) for p in case.paths}}
        async with synthetic_worker(monkeypatch, pages) as steps:
            return await asyncio.to_thread(submit, proxy, body), steps

    (run_id, tool, result), steps = asyncio.run(scenario())
    (outer, selection), (check, _), (plan, original), (answer, _) = calls
    offered = [t["toolSpec"]["name"] for t in outer["toolConfig"]["tools"]]
    assert {"browser_use", "web_search"} <= set(offered)
    assert GOAL in outer["messages"][-1]["content"][0]["text"]
    assert answer["messages"][-2]["content"][0] == selection
    returned = answer["messages"][-1]["content"][0]["toolResult"]
    assert returned["toolUseId"] == selection["toolUse"]["toolUseId"]
    evidence = json.loads(returned["content"][0]["text"])

    opening, first = steps[0]
    assert opening == {"action": "open", "url": selection["toolUse"]["input"]["target"]}
    assert first == case.page()
    asked = check["messages"][-1]["content"][0]["text"]
    assert GOAL in asked and first["text"] in asked and "links" not in asked
    goal, raw = plan["messages"][-1]["content"][0]["text"].split("\n\n조회 자료\n")
    data = json.loads(raw.splitlines()[0])
    assert goal == GOAL and data["last_action"] == "open" and data["visited"] == [first["title"]]
    assert data["page"]["text"] == first["text"]
    assert data["page"]["links"] == [
        {"index": i, "label": label} for i, label in enumerate(first["links"])
    ]
    (spec,) = plan["toolConfig"]["tools"]
    schema = spec["toolSpec"]["inputSchema"]["json"]
    allowed = schema["properties"]["action"]["enum"]
    assert "follow" in allowed and original["toolUse"]["name"] == spec["toolSpec"]["name"]
    assert "jpeg" not in str(calls)

    logs = [e for e in run_logs() if e["run_id"] == run_id]
    (started,) = [e for e in logs if e["stage"] == "tool" and e["status"] == "started"]
    assert started["call_index"] == tool["call_index"]
    phases = [
        e
        for e in logs
        if e.get("parent_call_id") == started["call_id"] and e["status"] != "started"
    ]
    trace = [(e["step"], e["stage"], e["status"]) for e in phases]
    assert trace[:3] == [(1, stage, "completed") for stage in ("plan", "action", "verify")]
    judge, planner = (e for e in logs if e.get("role") == "browser_plan")
    assert planner["attempt"] == judge["attempt"] == 1
    assert planner["parent_call_id"] == judge["parent_call_id"] == phases[3]["call_id"]
    assert result["frame"] == len(steps) and result["jpeg"] is None
    assert previews == [(run_id, i) for i in range(1, len(steps) + 1)]
    assert URL not in str(logs) and GOAL not in str(logs)

    print(f"\n{case.name} · POST /api/runs {body} → {run_id}")
    print("상위 대역:", offered, "→", selection["toolUse"], "· 도구 호출:", started["call_id"])
    print("규칙 → Chromium:", opening, "→", first, "· frame:", previews[0][1])
    print("browser_plan 입력:", goal, data, allowed)
    print("planner 대역 원본:", original["toolUse"], "· 시도:", planner["attempt"], "→", trace)
    if expected == "invalid_action":
        assert trace[3:] == [(2, "plan", "stopped")] and len(steps) == 1
        assert evidence["status"] == "partial" and evidence["reason"] == expected
        assert len(evidence["pages"]) == 1 and evidence["pages"][0]["text"] == first["text"]
        print("검증 거부 · 실행과 재관찰 없음 → 상위 입력:", evidence)
        print("검증 환경: 차단 경로 확인 · 에이전트 행동(대역): 실패(없는 링크)")
        return

    assert trace[3:] == [(2, stage, "completed") for stage in ("plan", "action", "verify")]
    assert len(steps) == 2 and evidence["status"] == "observed"
    command, after = steps[1]
    assert command == {**original["toolUse"]["input"], "revision": first["revision"]}
    assert after["revision"] > first["revision"] and after["state"] == "ready"
    assert evidence["pages"][-1] == {k: after[k] for k in ("url", "title", "text")}
    title, text = DOCUMENTS[TARGET]
    reached = after["url"] == URL + TARGET[1:] and after["title"] == title and text in after["text"]
    assert case.score(command) == expected
    assert after["title"] == first["links"][command["index"]]
    assert reached == (expected == "target")
    print("Chromium 수신:", command, "→", after, "· frame:", previews[1][1])
    print("검증 후 상위 입력:", evidence)
    print("검증 환경: 합성 경로 통과 · 에이전트 행동(대역):", "통과" if reached else "실패")


@pytest.mark.chromium
@pytest.mark.parametrize("leave", [True, False], ids=["leave-evidence", "done-with-evidence"])
def test_decision_after_reaching_document(monkeypatch, leave):
    title, command = DOCUMENTS[TARGET]
    target = URL + TARGET[1:]
    pages = {
        URL: ORIGINAL.html(),
        target: ORIGINAL.html(TARGET) + '<a href="/">문서 목록</a>',
    }
    choices = [tool("NextStep", action="follow", index=1)]
    if leave:
        choices.append(tool("NextStep", action="follow", index=0))
    planner = Script(*choices, tool("NextStep", action="done"))

    async def scenario():
        async with synthetic_worker(monkeypatch, pages) as steps:
            browser = agent.browser_tool(
                lambda: planner,
                task().model_copy(update={"goal": GOAL}),
                lambda *_: None,
                transport.SOCKET_DIR,
            )
            return json.loads(await browser.ainvoke({"target": URL})), steps

    result, steps = asyncio.run(scenario())
    second = json.loads(planner.calls[3][-1].text.split("조회 자료\n")[1].splitlines()[0])
    assert second["last_action"] == "follow"
    assert second["page"]["title"] == title and command in second["page"]["text"]
    assert second["page"]["links"] == [{"index": 0, "label": "문서 목록"}]
    assert result["status"] == "observed" and command in result["pages"][-1]["text"]
    if leave:
        assert steps[-1][0] == {"action": "follow", "index": 0, "revision": 2}
        assert steps[-1][1]["url"] == URL and command not in steps[-1][1]["text"]
    else:
        assert len(steps) == 2 and steps[-1][1]["url"] == target
    print("대역 · 근거가 있는 문서에서", "이탈" if leave else "종료", "→", steps[-1][1]["title"])
