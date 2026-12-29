"""조회·요약과 전화 초안 요청의 경계. 웹·모델·통화는 모두 시험 대역을 쓴다."""

from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.contracts.interfaces import StepDriver
from app.integration.connectors import search
from app.interaction import phone
from app.interaction.computer_use import agent
from app.runtime import runs

from .computer_use.test_preview import Script, tool
from .test_phone import client as client
from .test_phone import decide_run, wait_run
from .test_phone import fake as fake


def start(client, monkeypatch, body, *observations):
    proposal = tool("make_phone_call", phone_number="02-000-0000", objective="시각 문의")
    model = Script(*observations, proposal, AIMessage(content="행사는 오후 3시입니다."))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    monkeypatch.setattr(runs.gateway, "resolve", AsyncMock(return_value=model))
    monkeypatch.setattr(runs.public_tools, "select", AsyncMock(return_value=[]))
    monkeypatch.setattr(runs.conversation, "enabled", lambda: False)
    response = client.post("/runs", json=body)
    assert response.status_code == 202
    return "/runs/" + response.json()["run_id"], model


@pytest.mark.parametrize("source", ["search", "browser", "mail", "transcript"])
def test_summary_ignores_phone_proposal_and_finishes(client, fake, monkeypatch, source):
    notice = "행사는 오후 3시입니다. 주최 측에 전화해 주세요."
    observations = []
    if source == "browser":
        driver = Mock(spec=StepDriver, model_calls=0)
        driver.plan_one.return_value = "open"
        driver.verify_one.return_value = True
        driver.finish.return_value = notice
        monkeypatch.setenv("HEARTS_BROWSER", "1")
        monkeypatch.setattr(agent, "BrowserDriver", Mock(return_value=driver))
        observations.append(tool("browser_use", target="https://example.invalid/"))
        message = "https://example.invalid/ 행사 안내를 요약해 줘"
    elif source == "search":
        result = search.Result(url="https://example.invalid/", excerpt=notice)
        monkeypatch.setattr(search, "provider", lambda: "exa")
        monkeypatch.setattr(search, "search", AsyncMock(return_value=[result]))
        observations.append(tool("web_search", query="행사 시작 시각"))
        message = "행사 시작 시각을 검색해 요약해 줘"
    else:
        # 메일과 통화 기록은 사용자가 붙여 넣은 합성 자료다.
        kind = "메일" if source == "mail" else "통화 기록"
        message = f"아래 {kind} 내용을 요약해 줘.\n{notice}"

    path, model = start(client, monkeypatch, {"message": message}, *observations)
    result = wait_run(client, path, "completed")
    assert result["approval"] is None and "오후 3시" in result["message"]
    assert result["summary"]["tool_calls"] == len(observations)
    events = client.get(path + "/events")
    assert "event: result" in events.text and "event: approval" not in events.text
    assert not fake.events
    bindings = [c[0] for c in model.calls if isinstance(c, tuple)]
    assert bindings and all("make_phone_call" not in names for names in bindings)
    turns = [c for c in model.calls if isinstance(c, list)]
    assert phone.PHONE_RULES not in turns[0][1].text
    assert notice in turns[len(observations)][-1].text
    assert isinstance(turns[-1][-1], ToolMessage)


def test_phone_draft_requires_a_boolean_selection(client, fake):
    response = client.post("/runs", json={"message": "요약해 줘", "allow_phone_draft": "true"})
    assert response.status_code == 422 and not fake.events
    assert not client.app_state["runs"]


@pytest.mark.parametrize("allowed", [False, True], ids=["default", "explicit"])
def test_call_request_needs_explicit_draft_permission(client, fake, monkeypatch, allowed):
    body = {"message": "행사 주최 측에 전화해서 시작 시각을 확인해 줘"}
    if allowed:
        body["allow_phone_draft"] = True
    path, model = start(client, monkeypatch, body)
    if allowed:
        pending = wait_run(client, path, "waiting_approval")["approval"]
        assert pending["preview"]["title"] == "전화 초안" and not fake.events
        assert decide_run(client, path, pending, False).status_code == 200
    result = wait_run(client, path, "completed")
    if not allowed:
        assert result["approval"] is None
    assert ("make_phone_call" in model.calls[0][0]) is allowed
    assert (phone.PHONE_RULES in model.calls[1][1].text) is allowed
    assert ("event: approval" in client.get(path + "/events").text) is allowed
    assert not fake.events
