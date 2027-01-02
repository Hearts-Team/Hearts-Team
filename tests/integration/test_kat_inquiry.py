"""KAT 설정과 요청 형식을 가상 HTTP 응답으로 검증한다. 외부 통화는 없다."""

import asyncio
import json
from typing import get_args
from uuid import uuid4

import httpx
import pytest

from app.integration.connectors.kat import CallSpec, KatClient, KatError, KatSettings
from app.interaction.phone import ConfirmPayload


class KatAPI:
    def __init__(self):
        self.agents = []
        self.tools = {}
        self.dials = []

    def __call__(self, request):
        path = request.url.path
        data = json.loads(request.content) if request.content else None
        if path == "/group":
            result = [{"id": 1, "channelId": 2, "status": "ACTIVE"}]
        elif path == "/group/1/agent":
            if request.method == "POST":
                agent = len(self.agents) + 1
                result = {"id": agent, **data}
                self.agents.append(result)
                self.tools[agent] = []
            else:
                result = self.agents
        elif path.endswith("/tool"):
            tools = self.tools[int(path.split("/")[-2])]
            if request.method == "POST":
                result = {"hasAuthSecret": bool(data.pop("authSecret")), **data}
                tools.append(result)
            else:
                result = tools
        elif path == "/group/1/ai-outbound/calls":
            assert request.headers["Idempotency-Key"] == data["inputs"]["operationId"]
            self.dials.append(data)
            result = {"requestId": str(uuid4()), "status": "ACCEPTED"}
        else:
            pytest.fail(path)
        return httpx.Response(200, json={"code": "0", "result": result})


def make_client(api):
    settings = KatSettings("fake", "https://example.invalid/kat/result", "z" * 40)
    return KatClient(settings, httpx.MockTransport(api))


@pytest.mark.parametrize("options", [{}, {"inquiry_only": True}, {"confirm": True}])
def test_outbound_agents_introduce_themselves_as_iris_in_korean(options):
    api = KatAPI()
    asyncio.run(make_client(api).setup(**options))
    (agent,) = api.agents
    assert agent["name"].startswith("Iris-")
    assert agent["language"] == "KO"
    assert "아이리스 에이전트입니다" in agent["greeting"]
    assert "AI" in agent["greeting"]
    assert "아이리스 에이전트" in agent["prompt"]
    assert "Hearts" not in agent["greeting"] + agent["prompt"]
    assert not api.dials


def test_inquiry_uses_separate_agent_and_only_structured_report():
    api = KatAPI()
    client = make_client(api)
    _, _, normal = asyncio.run(client.setup())
    group, channel, inquiry = asyncio.run(client.setup(inquiry_only=True))
    assert inquiry != normal
    assert asyncio.run(client.setup(inquiry_only=True)) == (group, channel, inquiry)
    assert len(api.agents) == 2
    assert not api.dials
    assert "summary" in api.tools[normal][0]["inputSchema"]["properties"]
    assert len(api.tools[inquiry]) == 1
    tool = api.tools[inquiry][0]
    assert tool["inputBindings"] == {
        "operationId": {"source": "OUTBOUND_INPUT", "field": "operationId"}
    }
    schema = tool["inputSchema"]
    fields = schema["properties"]
    assert set(schema["required"]) == set(fields) == {"operationId", "outcome", "alternatives"}
    assert set(fields["outcome"]["enum"]) == {
        "ANSWERED",
        "ALTERNATIVE",
        "DECLINED",
        "NEEDS_USER",
        "UNKNOWN",
    }
    assert fields["alternatives"]["type"] == "array"
    assert fields["alternatives"]["items"] == {"type": "string"}
    # 수신부는 한국 시각만 받는다. 지시문이 이를 알리지 않으면 답을 받고도 잃는다.
    prompt = api.agents[1]["prompt"]
    assert "+09:00처럼 날짜와 한국 시간대를 붙여" in prompt and "400으로 답하면" in prompt
    operation = uuid4()
    spec = CallSpec(phone_number="0200000000", objective="가능한 시간만 문의")
    asyncio.run(client.make_phone_call(group, channel, inquiry, operation, spec))
    assert len(api.dials) == 1
    assert api.dials[0]["agentId"] == inquiry
    assert api.dials[0]["record"] is False
    assert api.dials[0]["inputs"]["operationId"] == str(operation)
    # 확정 전화와 같이 시각 예시와 400 재전송을 안내한다. 12/29 시험 통화의 보고가 400으로 끝났다.
    prompt = api.agents[1]["prompt"]
    assert "+09:00처럼" in prompt and "400으로 답하면" in prompt
    assert len(prompt) <= 8000


def test_confirm_agent_is_separate_and_its_tool_fits_the_report_we_accept():
    api = KatAPI()
    client = make_client(api)
    _, _, inquiry = asyncio.run(client.setup(inquiry_only=True))
    before = json.dumps([api.agents, api.tools], sort_keys=True)
    _, _, confirm = asyncio.run(client.setup(confirm=True))
    assert confirm != inquiry
    assert asyncio.run(client.setup(confirm=True))[2] == confirm
    assert len(api.agents) == 2 and not api.dials
    # 확정 에이전트를 만들어도 문의 전용 에이전트의 지시와 도구는 그대로다.
    assert json.dumps([api.agents[:1], {1: api.tools[1]}], sort_keys=True) == before
    prompt = api.agents[1]["prompt"]
    assert "다시 읽고" in prompt and "확정된 것이 맞습니까?" in prompt
    # KAT 문서의 한도. 넘으면 에이전트를 만들지 못해 발신이 막힌다.
    assert len(prompt) <= 8000 and len(api.agents[1]["greeting"]) <= 600
    (tool,) = api.tools[confirm]
    fields = tool["inputSchema"]["properties"]
    assert set(tool["inputSchema"]["required"]) == set(fields) == set(ConfirmPayload.model_fields)
    allowed = {"type", "description", "enum", "items"}
    assert all(set(field) <= allowed for field in fields.values())
    assert all(len(field.get("description", "")) <= 300 for field in fields.values())
    for name in ("outcome", "booking"):
        accepted = get_args(ConfirmPayload.model_fields[name].annotation)
        assert set(fields[name]["enum"]) == set(accepted)
    with pytest.raises(ValueError):
        asyncio.run(client.setup(inquiry_only=True, confirm=True))


def test_confirm_agent_is_told_what_the_server_checks_for_a_new_booking():
    """서버는 새 예약도 예약처가 맞는지와 끝나는 시각을 대조한다. 알리지 않으면 잡고도 미확인으로 끝난다."""
    api = KatAPI()
    _, _, confirm = asyncio.run(make_client(api).setup(confirm=True))
    prompt = api.agents[0]["prompt"]
    assert "새 예약을 잡는 전화면 예약을 받는 곳이 맞는지 먼저 물으세요." in prompt
    assert "끝나는 시각도 같은 구간 안이어야 합니다." in prompt
    assert "넘으면 확정하지 말고" in prompt and "구간을 넘겨 끝나는 시간만 가능하면" in prompt
    (tool,) = api.tools[confirm]
    _, booking = tool["inputSchema"]["properties"]["booking"]["description"].split("새 예약이면")
    assert [booking.count(word) for word in (" MATCHED", "MISMATCHED", "UNKNOWN")] == [1, 1, 1]


@pytest.mark.parametrize("mode", ["inquiry_only", "confirm"])
@pytest.mark.parametrize("drift", ["extra_tool", "changed_tool", "changed_prompt"])
def test_inquiry_aborts_if_provider_configuration_changed(drift, mode):
    api = KatAPI()
    client = make_client(api)
    _, _, inquiry = asyncio.run(client.setup(**{mode: True}))
    if drift == "extra_tool":
        api.tools[inquiry].append({"name": "unexpected"})
    elif drift == "changed_tool":
        api.tools[inquiry][0]["inputSchema"]["properties"]["outcome"]["enum"].append("CONFIRMED")
    else:
        api.agents[0]["prompt"] = "변경된 지침"
    with pytest.raises(KatError):
        asyncio.run(client.setup(**{mode: True}))
    assert not api.dials


@pytest.mark.parametrize("mode", ["inquiry_only", "confirm"])
@pytest.mark.parametrize("url,secret", [("", ""), ("https://example.invalid/kat/result", "")])
def test_inquiry_requires_callback_before_any_provider_request(url, secret, mode):
    def unexpected(_):
        pytest.fail("결과 수신 설정 없이 KAT에 요청함")

    client = KatClient(KatSettings("fake", url, secret), httpx.MockTransport(unexpected))
    with pytest.raises(KatError):
        asyncio.run(client.setup(**{mode: True}))
