"""기존 공공 API의 페이지 입력과 전송을 실제 외부 통신 없이 확인한다."""

import asyncio
import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from app.contracts import ToolOutcome
from app.integration import public_tools, tool_registry
from app.integration.connectors import public_data
from app.integration.tool_registry import catalog

KEY = "fixture-only+key"


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", KEY)
    monkeypatch.setenv(
        "PUBLIC_DATA_API_IDS", ",".join(t["source"]["id"] for t in catalog().values())
    )
    connection = MagicMock()
    monkeypatch.setattr(public_data, "HTTPSConnection", connection)
    response = connection.return_value.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"data":[]}'
    return connection


def invoke(name, **args):
    return asyncio.run(
        public_tools.spec(name).tool.ainvoke(
            {"type": "tool_call", "name": name, "args": args, "id": "test"}
        )
    )


def test_only_paginated_gets_offer_optional_page():
    # 원본에 적힌 페이지 이름·건수를 기준으로, 모델에 전달되는 명세를 전부 대조한다.
    for line in (tool_registry.CATALOG / "tools.jsonl").read_text().splitlines():
        raw = json.loads(line)
        req = raw["request"]
        schema = convert_to_openai_tool(public_tools.spec(raw["name"]).tool)["function"][
            "parameters"
        ]
        pages = [
            key
            for key in req["defaults"]
            if key.lower() in {"pageno", "pageindex", "currentpage", "page"}
        ]
        # 전체를 한 번에 받아 정렬하는 도구는 페이지를 넘길 수 없다.
        whole = req["defaults"].get("numOfRows") == "100"
        if req["method"] != "GET" or not pages or whole:
            assert "page" not in schema["properties"]
            continue
        (key,) = pages
        field = schema["properties"]["page"]
        assert field["type"] == "integer" and field["minimum"] == field["default"] == 1
        assert "page" not in schema.get("required", [])
        assert catalog()[raw["name"]]["request"]["aliases"].get("page", "page") == key


@pytest.mark.parametrize(
    "name, page_key, size_key, filters",
    [
        ("kr_icn_parking", "pageNo", "numOfRows", {}),
        ("kr_sejong_prices", "pageIndex", "pageUnit", {}),
        ("kr_chungbuk_prices", "currentPage", "perPage", {}),
        ("kr_kmooc", "Page", "Size", {}),
        ("kr_lh_housing", "PAGE", "PG_SZ", {}),
        ("kr_gov_benefits", "page", "perPage", {"keyword": "훈련"}),
        ("kr_welfare", "pageNo", "numOfRows", {"searchWrd": "교육"}),
    ],
)
def test_get_keeps_filters_and_page_size(http, name, page_key, size_key, filters):
    req = catalog()[name]["request"]
    if req.get("format") == "xml":
        http.return_value.getresponse.return_value.__enter__.return_value.read.return_value = (
            b"<response><servList><servNm>Test</servNm></servList></response>"
        )
    args = filters | {"page": 2}
    for params in (filters, args, filters):
        msg = invoke(name, **params)
        assert KEY not in msg.text
        if req.get("format") == "xml":
            result = json.loads(msg.text)
            assert result["rows"] == [{"servNm": "Test"}]
            assert result["requested_page"] == params.get("page", 1)
        else:
            assert msg.artifact == ToolOutcome.UNKNOWN
    assert http.call_count == 3
    calls = http.return_value.request.call_args_list
    assert len(calls) == 3
    for sent, page in zip(calls, (1, 2, 1), strict=True):
        method, path = sent.args
        assert method == "GET" and urlsplit(path).path == urlsplit(req["url"]).path
        query = parse_qs(urlsplit(path).query)
        assert query[page_key] == [str(page)] and query[size_key] == ["5"]
        assert query[req["key_param"]] == [KEY]
        assert page_key == "page" or "page" not in query
        for field, value in filters.items():
            assert query[req["aliases"].get(field, field)] == [value]


@pytest.mark.parametrize("page", [0, -1, True, 1.0, None, "2"])
def test_invalid_pages_never_forwarded(http, page):
    name = "kr_icn_parking"
    with pytest.raises(ValidationError):
        invoke(name, page=page)
    _, status = asyncio.run(public_data.lookup(catalog()[name], {"page": page}))
    assert status == ToolOutcome.FAILED
    http.assert_not_called()


def test_no_raw_parameter_override_unpaged_service_or_unapproved_page(http, monkeypatch):
    for name, args in [
        ("kr_icn_parking", {"pageNo": 3}),
        ("kr_icn_parking", {"page": 2, "numOfRows": 50}),
        ("kr_bus_route", {"cityCode": "11", "routeId": "test", "page": 2}),
        ("kr_business_status", {"business_number": "0000000000", "page": 2}),
    ]:
        with pytest.raises(ValidationError):
            invoke(name, **args)
        _, status = asyncio.run(public_data.lookup(catalog()[name], args))
        assert status == ToolOutcome.FAILED
    monkeypatch.delenv("PUBLIC_DATA_API_IDS")
    assert invoke("kr_icn_parking", page=2).artifact == ToolOutcome.FAILED
    http.assert_not_called()
