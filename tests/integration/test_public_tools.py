"""실제 기관·AWS에 요청하지 않고 등록, 전송 경계와 LLM 입력까지 확인한다."""

import asyncio
import json
from threading import Barrier
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import ValidationError

from app.contracts import ToolOutcome
from app.integration import public_tools
from app.integration.connectors import public_data, titan
from app.integration.tool_registry import catalog
from app.runtime import runs
from tests.interaction.computer_use.test_preview import Script, task
from tools.public_catalog import CATALOG_QUERIES


@pytest.fixture
def configured(monkeypatch):
    for var in (
        "EXA_API_KEY",
        "TAVILY_API_KEY",
        "HEARTS_MEMORY",
        "HEARTS_BROWSER",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", "keyword")
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-only+key")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15154918, 15095047")
    send = Mock()
    monkeypatch.setattr(public_data, "_get", send)
    return send


def call(name, **args):
    return dict(type="tool_call", name=name, args=args, id="test")


def test_model_only_sees_selected_fields_and_no_credentials(configured, monkeypatch):
    specs = asyncio.run(public_tools.select("용인시 미용실 인허가와 영업 상태"))
    assert [s.tool.name for s in specs] == ["kr_salons"]
    salon = specs[0].tool
    configured.return_value = {
        "response": {
            "body": {
                "items": {
                    "item": [
                        {
                            "BPLC_NM": "가상미용실",
                            "phone": "ignored",
                            "DAT_UPDT_PNT": "fixture-only+key",
                            "ROAD_NM_ADDR": "https://example.org",
                        },
                        {"BPLC_NM": {"nested": "ignored"}},
                        {"BPLC_NM": "X" * 240},
                    ]
                }
            }
        }
    }
    args = call(salon.name, OPN_ATMY_GRP_CD_EQ="1234567", ROAD_NM_ADDR_LIKE="가상동")
    msg = asyncio.run(salon.ainvoke(args))
    path, params = configured.call_args.args
    assert path.endswith("/beauty_salons_v2/info_v2")
    assert params["serviceKey"] == "fixture-only+key"
    assert params["cond[ROAD_NM_ADDR::LIKE]"] == "가상동"
    assert "ignored" not in msg.text and "fixture-only" not in msg.text
    assert json.loads(msg.text)["rows"] == [{"BPLC_NM": "가상미용실"}]
    assert msg.artifact == ToolOutcome.SUCCEEDED
    with pytest.raises(ValidationError):
        asyncio.run(salon.ainvoke(call(salon.name, serviceKey="not-allowed")))
    with pytest.raises(ValidationError):
        asyncio.run(salon.ainvoke(call(salon.name)))
    denied = asyncio.run(salon.ainvoke(call(salon.name, OPN_ATMY_GRP_CD_EQ="https://example.org")))
    assert denied.artifact == ToolOutcome.FAILED
    monkeypatch.delenv("PUBLIC_DATA_API_IDS")
    assert asyncio.run(salon.ainvoke(args)).artifact == ToolOutcome.FAILED
    assert not asyncio.run(public_tools.select("미용실"))
    configured.assert_called_once()


def test_transport_failure_and_unknown_response(configured):
    parking = public_tools.spec("kr_icn_parking").tool
    configured.side_effect = [
        TimeoutError("fixture-only+key"),
        {"error": "ignored"},
        [{"floor": str(i)} for i in range(10)],
    ]
    failed, empty, ok = [asyncio.run(parking.ainvoke(call(parking.name))) for _ in range(3)]
    assert failed.artifact == ToolOutcome.FAILED and "fixture-only" not in failed.text
    assert empty.artifact == ToolOutcome.UNKNOWN and "ignored" not in empty.text
    assert len(json.loads(ok.text)["rows"]) == 5


@pytest.mark.parametrize(
    "status,body",
    [
        (302, b""),
        (401, b""),
        (200, b" " * (public_data.MAX_BYTES + 1)),
        (200, b"<xml>"),
        (200, b"[]"),
    ],
)
def test_fixed_https_json_only(status, body, monkeypatch):
    from unittest.mock import MagicMock

    client = MagicMock()
    monkeypatch.setattr(public_data, "HTTPSConnection", client)
    conn = client.return_value
    response = conn.getresponse.return_value.__enter__.return_value
    response.status = status
    response.read.return_value = body
    if body == b"[]":
        assert public_data._get("/test", {"q": "key+a&b"}) == []
    else:
        with pytest.raises(ValueError):
            public_data._get("/test", {"q": "key+a&b"})
    assert client.call_args.args == ("apis.data.go.kr",)
    assert conn.request.call_count == 1 and conn.request.call_args.args[0] == "GET"
    assert parse_qs(urlsplit(conn.request.call_args.args[1]).query) == {"q": ["key+a&b"]}
    conn.close.assert_called_once()


def test_two_approved_tools_run_in_parallel_through_agent(monkeypatch, configured):
    names = ["kr_icn_parking", "kr_icn_arrival_crowds"]
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", ",".join(catalog()[n]["source"]["id"] for n in names))
    barrier = Barrier(2, timeout=3)

    def service(path, params):
        barrier.wait()
        if path.endswith("/getTrackingParking"):
            return {"floor": "가상 1층", "parking": 10, "parkingarea": 25}
        return {"airport": "가상 공항", "extra": "ignored"}

    configured.side_effect = service
    model = Script(
        AIMessage(content="", tool_calls=[{"name": n, "args": {}, "id": n} for n in names]),
        AIMessage(content="조회 완료"),
    )
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def run():
        agent = runs.Run("인천공항 주차 가능 대수랑 입국장 혼잡도", "bedrock", task().scope)
        await agent.worker
        assert agent.view().message == "조회 완료"

    asyncio.run(run())
    assert set(names) <= set(model.calls[0][0])
    messages = [m for m in model.calls[-1] if isinstance(m, ToolMessage)]
    assert {m.name for m in messages} == set(names)
    assert all(
        "rows" in m.text and "fixture-only" not in m.text and "ignored" not in m.text
        for m in messages
    )
    assert configured.call_count == 2


def test_no_approval_or_arbitrary_url(configured):
    entry = catalog()["kr_icn_parking"]
    unapproved = catalog()["kr_icn_arrival_crowds"]
    for item in (
        unapproved,
        {**entry, "request": {**entry["request"], "url": "https://example.org/path"}},
    ):
        _, outcome = asyncio.run(public_data.lookup(item, {}))
        assert outcome == ToolOutcome.FAILED
    configured.assert_not_called()


@pytest.mark.parametrize(
    ("expected_tool", "count"),
    [("kr_icn_arrival_details", 6), ("kr_bus_route", 5), ("kr_pet_grooming", 3)],
)
def test_agent_binds_union_once_without_executing_candidates(
    monkeypatch, configured, expected_tool, count
):
    cases = [json.loads(line) for line in CATALOG_QUERIES.read_text().splitlines()]
    case = next(c for c in cases if c["expected"] == [expected_tool])
    embed = AsyncMock(return_value=(tuple(case["vector"]), 1))
    monkeypatch.setattr(titan, "embed", embed)
    monkeypatch.delenv("PUBLIC_DATA_SEARCH")
    monkeypatch.setenv(
        "PUBLIC_DATA_API_IDS", ",".join(t["source"]["id"] for t in catalog().values())
    )
    model = Script(AIMessage(content="확인했습니다."))
    monkeypatch.setattr(runs, "build_model", lambda mode: model)

    async def run():
        agent = runs.Run(case["query"], "bedrock", task().scope)
        await agent.worker
        assert agent.view().message == "확인했습니다."

    asyncio.run(run())
    tools = model.calls[0][0]
    public = [name for name in tools if name.startswith("kr_")]
    assert len(set(public)) == len(public) == count
    assert expected_tool in public and "get_schedule" in tools
    embed.assert_awaited_once_with(case["query"])
    configured.assert_not_called()
