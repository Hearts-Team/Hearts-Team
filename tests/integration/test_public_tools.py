"""실제 기관·AWS에 요청하지 않고 등록, 전송 경계와 LLM 입력까지 확인한다."""

import asyncio
import json
from datetime import datetime
from threading import Barrier
from unittest.mock import ANY, AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import ValidationError

from app.contracts import ToolOutcome
from app.integration import public_tools
from app.integration.connectors import public_data, titan
from app.integration.tool_registry import catalog, merge_candidates, rank
from app.runtime import AgentRuntime, runs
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
    assert "cond[BPLC_NM::LIKE]" not in params and None not in params.values()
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


def test_replacing_approval_revokes_previous_tool_and_uses_current_key(configured, monkeypatch):
    query = "인천공항 주차장과 입국장 혼잡도"
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", catalog()["kr_icn_parking"]["source"]["id"])
    (parking,) = asyncio.run(public_tools.select(query))
    assert parking.tool.name == "kr_icn_parking"

    arrivals_id = catalog()["kr_icn_arrival_crowds"]["source"]["id"]
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", f"unknown,{arrivals_id}")
    (arrivals,) = asyncio.run(public_tools.select(query))
    assert arrivals.tool.name == "kr_icn_arrival_crowds"
    denied = asyncio.run(parking.tool.ainvoke(call(parking.tool.name)))
    assert denied.artifact == ToolOutcome.FAILED
    configured.assert_not_called()

    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "replacement-key")
    configured.return_value = {"airport": "가상 공항"}
    result = asyncio.run(arrivals.tool.ainvoke(call(arrivals.tool.name)))
    assert result.artifact == ToolOutcome.SUCCEEDED
    configured.assert_called_once()
    assert configured.call_args.args[1]["serviceKey"] == "replacement-key"


@pytest.mark.parametrize("withdrawn", ["PUBLIC_DATA_API_IDS", "PUBLIC_DATA_SERVICE_KEY"])
def test_selection_rechecks_approval_after_ranking(configured, monkeypatch, withdrawn):
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", "hybrid")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", catalog()["kr_icn_parking"]["source"]["id"])
    retrieve = public_tools.retrieve

    async def withdraw_after_ranking(*args, **kwargs):
        matches = await retrieve(*args, **kwargs)
        assert [m.tool["name"] for m in matches] == ["kr_icn_parking"]
        monkeypatch.delenv(withdrawn)
        return matches

    monkeypatch.setattr(public_tools, "retrieve", withdraw_after_ranking)
    assert not asyncio.run(public_tools.select("ICN parking availability"))
    configured.assert_not_called()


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
        (200, b'{"response":{"header":{"resultCode":"30"}}}'),
        (200, b'{"OpenAPI_ServiceResponse":{"cmmMsgHeader":{"returnReasonCode":"04"}}}'),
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
    attempt = public_data.ApiAttempt("public_data", "lookup")
    if body == b"[]":
        assert public_data._get("/test", {"q": "key+a&b"}, attempt=attempt) == []
    else:
        with pytest.raises(ValueError):
            public_data._get("/test", {"q": "key+a&b"}, attempt=attempt)
    assert client.call_args.args == ("apis.data.go.kr",)
    assert conn.request.call_count == 1 and conn.request.call_args.args[0] == "GET"
    assert parse_qs(urlsplit(conn.request.call_args.args[1]).query) == {"q": ["key+a&b"]}
    conn.close.assert_called_once()


@pytest.mark.parametrize(
    "name, invalid, corrected",
    [
        ("kr_gyeongbuk_markets", {"no": "3"}, {"no": 3}),
        ("kr_gyeongbuk_markets", {"no": 3, "extra": "unused"}, {"no": 3}),
        ("kr_daejeon_bikes", {"extra": "unused"}, {}),
    ],
)
def test_invalid_public_query_only_runs_after_correction(monkeypatch, name, invalid, corrected):
    lookup = AsyncMock(return_value=("확인", ToolOutcome.SUCCEEDED))
    monkeypatch.setattr(public_data, "lookup", lookup)
    model = Script(
        AIMessage(content="", tool_calls=[call(name, **invalid)]),
        AIMessage(content="", tool_calls=[{**call(name, **corrected), "id": "fixed"}]),
        AIMessage(content="완료"),
    )
    events = []
    runtime = AgentRuntime(model, tools=[public_tools.spec(name)])
    result = asyncio.run(runtime.run(task(), on_event=events.append))

    assert result.message == "완료"
    feedback = [m for m in model.calls[-1] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in feedback] == ["test", "fixed"]
    expected = "지원하지 않는 항목" if "extra" in invalid else "no"
    assert expected in feedback[0].text
    assert "extra" not in feedback[0].text and "unused" not in feedback[0].text
    assert events[-1].tool_calls == 1
    lookup.assert_awaited_once_with(catalog()[name], corrected | {"page": 1})


def test_two_approved_tools_run_in_parallel_through_agent(monkeypatch, configured, run_logs):
    names = ["kr_icn_parking", "kr_icn_arrival_crowds"]
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", ",".join(catalog()[n]["source"]["id"] for n in names))
    barrier = Barrier(2, timeout=3)

    def service(path, params, *, attempt):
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
    logs = run_logs()
    assert [r["status"] for r in logs if r["stage"] == "public_select"] == ["started", "completed"]
    calls = [r for r in logs if r["stage"] == "tool"]
    assert len({r["call_id"] for r in calls}) == 2
    assert {r["tool_name"] for r in calls} == {"public_data"}
    waits = [r for r in logs if r["stage"] == "public_api_wait"]
    assert len(waits) == 4 and len({r["call_id"] for r in waits}) == 2
    for parent in {r["call_id"] for r in calls}:
        begin, end = [r for r in waits if r["parent_call_id"] == parent]
        assert (begin["status"], end["status"]) == ("started", "completed")
        assert begin["call_id"] == end["call_id"]
    assert len({r["run_id"] for r in logs}) == 1
    assert all(word not in str(logs) for word in [*names, "fixture-only", "가상 공항", "인천공항"])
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
def test_agent_binds_local_candidates_once_without_executing_them(
    monkeypatch, configured, expected_tool, count
):
    cases = [json.loads(line) for line in CATALOG_QUERIES.read_text().splitlines()]
    case = next(c for c in cases if c["expected"] == [expected_tool])
    # 저장된 합성 벡터의 과거 합집합과 현재 제품의 키워드 후보를 구분한다.
    names = set(catalog())
    keyword = rank(case["query"], names)
    semantic = rank(case["query"], names, mode="titan", vector=titan.validate(case["vector"]))
    saved = merge_candidates(keyword, semantic)
    assert len(saved) == count and expected_tool in {m.tool["name"] for m in saved}
    sdk = Mock(side_effect=AssertionError)
    monkeypatch.setattr("boto3.client", sdk)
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
    assert len(set(public)) == len(public) <= 6
    assert {m.tool["name"] for m in keyword} <= set(public)
    assert expected_tool in public and "get_schedule" in tools
    sdk.assert_not_called()
    configured.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    [
        b"<!DOCTYPE root [<!ENTITY data 'test'>]><root>&data;</root>",
        b"<html><body>fallback</body></html>",
        b"<item>incomplete",
        b"<response><resultCode>30</resultCode></response>",
        b"<response><returnAuthMsg>invalid</returnAuthMsg></response>",
        "<item/>".encode("utf-16-le"),
    ],
)
def test_reject_xml_error_or_unsafe_payload(raw):
    with pytest.raises(ValueError):
        public_data._xml(raw)


def test_parse_public_xml_and_exclude_header_or_private_fields(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15090532")
    raw = """<response xmlns="urn:test"><header><resultCode>00</resultCode></header>
        <servList><servNm>가상지원</servNm><person>ignored</person></servList>
        <item><servNm>두 번째</servNm><servDgst>fixture-only+key</servDgst></item>
        </response>"""
    configured.return_value = public_data._xml(raw.encode())
    tool = public_tools.spec("kr_welfare").tool
    msg = asyncio.run(tool.ainvoke(call(tool.name, searchWrd="지원")))
    assert configured.call_args.kwargs == {"xml": True, "attempt": ANY}
    assert json.loads(msg.text)["rows"] == [{"servNm": "가상지원"}, {"servNm": "두 번째"}]
    assert public_data._xml(b"<response><resultCode>03</resultCode></response>") == []
    assert public_data._rows(
        {"header": {"stdrYm": "202401"}, "body": [{"bizesNm": "가상 매장"}]},
        {"stdrYm": "", "bizesNm": ""},
        "key",
    ) == [{"bizesNm": "가상 매장"}]


def test_status_post_only_accepts_one_business_number(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15081808")
    tool = public_tools.spec("kr_business_status").tool
    number = "1234567890"
    configured.return_value = {"data": [{"b_no": number, "b_stt": "계속사업자"}]}
    msg = asyncio.run(tool.ainvoke(call(tool.name, business_number=number)))
    path, query = configured.call_args.args
    assert path == "/api/nts-businessman/v1/status"
    assert configured.call_args.kwargs["host"] == "api.odcloud.kr"
    assert json.loads(configured.call_args.kwargs["body"]) == {"b_no": [number]}
    assert number not in str(query) and "business_number" not in query
    assert json.loads(msg.text)["rows"] == [{"b_stt": "계속사업자"}]
    assert number not in msg.text and "fixture-only" not in msg.text
    for bad in (["1234567890"], "123456789a", "12345678900"):
        with pytest.raises(ValidationError):
            asyncio.run(tool.ainvoke(call(tool.name, business_number=bad)))
    entry = catalog()[tool.name]
    for url in (
        "https://api.odcloud.kr/api/nts-businessman/v1/validate",
        "https://example.org/api/nts-businessman/v1/status",
    ):
        modified = {**entry, "request": {**entry["request"], "url": url}}
        _, outcome = asyncio.run(public_data.lookup(modified, {"business_number": number}))
        assert outcome == ToolOutcome.FAILED
    configured.assert_called_once()


@pytest.mark.parametrize(
    ("args", "operation"),
    [({}, "getAPTLttotPblancDetail"), ({"supply": "remaining"}, "getRemndrLttotPblancDetail")],
)
def test_applyhome_operation_and_no_data(configured, monkeypatch, args, operation):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15098547")
    tool = public_tools.spec("kr_applyhome").tool
    configured.return_value = {"currentCount": 0, "data": []}
    msg = asyncio.run(tool.ainvoke(call(tool.name, address="가상동", **args)))
    path, query = configured.call_args.args
    assert configured.call_args.kwargs == {"host": "api.odcloud.kr", "attempt": ANY}
    assert path == f"/api/ApplyhomeInfoDetailSvc/v1/{operation}"
    assert query["cond[HSSPLY_ADRES::LIKE]"] == "가상동" and "supply" not in query
    assert not any(v is None for v in query.values())
    assert msg.artifact == ToolOutcome.UNKNOWN


def test_public_text_is_whole_and_private_values_stay_out():
    text = "안내 문구입니다. " * 45
    row = {
        "itemName": "가상약",
        "atpnQesitm": text + "\r\n끝",
        "atpnWarnQesitm": "경고\nfixture-only+key",
        "depositMethodQesitm": "가" * 1501,
    }
    assert public_data._rows([row], row, "fixture-only+key") == [
        {"itemName": "가상약", "atpnQesitm": text + " 끝"}
    ]


def test_intercity_bus_search_and_schedule_are_separate(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15098541")
    tool = public_tools.spec("kr_intercity_buses").tool
    configured.return_value = {"items": [{"terminalId": "T1", "terminalNm": "가상터미널"}]}
    result = asyncio.run(tool.ainvoke(call(tool.name, terminalNm="가상")))
    assert configured.call_args.args[0].endswith("/GetSuberbsBusTrminlList")
    assert json.loads(result.text)["rows"] == configured.return_value["items"]
    configured.return_value = {"body": {"totalCount": 0, "items": []}}
    trip = dict(depTerminalId="T1", arrTerminalId="T2")
    result = asyncio.run(tool.ainvoke(call(tool.name, **trip)))
    assert configured.call_args.args[0].endswith("/GetStrtpntAlocFndSuberbsBusInfo")
    assert result.artifact == ToolOutcome.UNKNOWN
    outside = asyncio.run(tool.ainvoke(call(tool.name, **trip, depPlandTime="21000101")))
    assert outside.artifact == ToolOutcome.UNKNOWN and "당일" in outside.text
    for args in ({}, {"depTerminalId": "T1"}, {**trip, "terminalNm": "가상"}):
        assert asyncio.run(tool.ainvoke(call(tool.name, **args))).artifact == ToolOutcome.FAILED
    assert configured.call_count == 2


def test_earthquakes_always_send_both_dates(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", public_data.EARTHQUAKES)
    tool = public_tools.spec("kr_earthquakes").tool
    configured.return_value = {"body": {"items": [{"loc": "가상 해역", "mt": 2.1}]}}
    result = asyncio.run(tool.ainvoke(call(tool.name)))
    assert result.artifact == ToolOutcome.SUCCEEDED
    sent = configured.call_args.args[1]
    first, last = (datetime.strptime(sent[name], "%Y%m%d") for name in ("fromTmFc", "toTmFc"))
    assert (last - first).days == 2
    asyncio.run(tool.ainvoke(call(tool.name, fromTmFc="20270101")))
    assert configured.call_args.args[1]["fromTmFc"] == "20270101"


def test_loan_rates_name_the_bank_and_start_with_the_lowest(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", public_data.JEONSE_RATES)
    tool = public_tools.spec("kr_jeonse_rates").tool
    banks = [("가상 미취급", "0"), ("가상 높은", "5.82"), ("가상 낮은", "4.5")]
    configured.return_value = {
        "body": {"items": [{"organId": name, "interest4_1": rate} for name, rate in banks]}
    }
    rows = json.loads(asyncio.run(tool.ainvoke(call(tool.name))).text)["rows"]
    assert [(row["organId"], row["interest4_1"]) for row in rows] == [
        ("가상 낮은", "4.5"),
        ("가상 높은", "5.82"),
    ]


def test_air_quality_uses_the_latest_measurement_of_one_station(configured, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", public_data.AIR_QUALITY)
    tool = public_tools.spec("kr_air_quality").tool
    times = ["2027-01-01 01:00:00", "2027-01-02 12:00:00", "2027-01-02 11:00:00"]
    configured.return_value = {
        "body": {"items": [{"msrstnNm": "Gasang-gu", "msrmtYmd": t, "pmDnst": "14"} for t in times]}
    }
    result = asyncio.run(tool.ainvoke(call(tool.name, msrstnNm="Gasang-gu")))
    assert [row["msrmtYmd"] for row in json.loads(result.text)["rows"]] == [times[1]]
    assert configured.call_args.args[1]["numOfRows"] == "100"
    # 측정소 없이는 전국의 가장 오래된 값이 온다.
    with pytest.raises(ValidationError):
        asyncio.run(tool.ainvoke(call(tool.name)))
