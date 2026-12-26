"""조회 요청의 도구 선택과 승인 경계. 모델·검색·전화는 모두 시험 대역을 쓴다."""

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


def proposal():
    return tool("make_phone_call", phone_number="02-000-0000", objective="시각 문의")


@pytest.mark.parametrize("browser", [False, True])
def test_summary_ignores_phone_proposal_and_finishes(client, fake, monkeypatch, browser):
    notice = "행사는 오후 3시입니다. 참석 여부를 전화로 알려 주세요."
    if browser:
        driver = Mock(spec=StepDriver, model_calls=0)
        driver.plan_one.return_value = "open"
        driver.verify_one.return_value = True
        driver.finish.return_value = notice
        monkeypatch.setenv("HEARTS_BROWSER", "1")
        monkeypatch.setattr(agent, "BrowserDriver", Mock(return_value=driver))
        first = tool("browser_use", target="https://example.invalid/")
        message = "https://example.invalid/ 행사 안내를 요약해 줘"
    else:
        monkeypatch.setenv("EXA_API_KEY", "fixture-only")
        result = search.Result(url="https://example.invalid/", excerpt=notice)
        monkeypatch.setattr(search, "search", AsyncMock(return_value=[result]))
        first = tool("web_search", query="행사 시작 시각")
        message = "행사 시작 시각을 찾아 안내를 요약해 줘"
    model = Script(first, proposal(), AIMessage(content="오후 3시입니다."))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    run_id = client.post("/runs", json={"message": message}).json()["run_id"]
    path = f"/runs/{run_id}"
    result = wait_run(client, path, "completed")
    assert result["approval"] is None and "오후 3시" in result["message"]
    assert result["summary"]["tool_calls"] == 1
    assert "event: approval" not in client.get(path + "/events").text
    assert not fake.events
    bindings = [c[0] for c in model.calls if isinstance(c, tuple)]
    assert bindings and all("make_phone_call" not in names for names in bindings)
    turns = [c for c in model.calls if isinstance(c, list)]
    assert phone.PHONE_RULES not in turns[0][1].text
    assert notice in turns[1][-1].text
    assert isinstance(turns[2][-1], ToolMessage) and "조회" in turns[2][-1].text


def test_lookup_and_requested_call_still_needs_approval(client, fake, monkeypatch):
    model = Script(proposal(), AIMessage(content="발신하지 않았습니다."))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)
    body = {"message": "영업시간을 검색하고 매장에 전화해서 확인해 줘"}
    path = "/runs/" + client.post("/runs", json=body).json()["run_id"]
    pending = wait_run(client, path, "waiting_approval")["approval"]
    assert pending["preview"]["title"] == "전화 초안" and not fake.events
    assert "make_phone_call" in model.calls[0][0] and phone.PHONE_RULES in model.calls[1][1].text
    assert decide_run(client, path, pending, False).status_code == 200
    wait_run(client, path, "completed")
    assert not fake.events
