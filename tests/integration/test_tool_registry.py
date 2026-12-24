"""카탈로그와 실제로 생성해 보관한 Titan 벡터의 오프라인 검사."""

import asyncio
import io
import json
import re
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.integration import public_tools
from app.integration.connectors import titan
from app.integration.tool_registry import catalog, rank, retrieve, vectors
from tools.public_catalog import QUERIES


def test_catalog_distinct_sources_and_schemas():
    items = list(catalog().values())
    assert len(items) >= 100
    assert len({t["source"]["id"] for t in items}) == len(items)
    assert len({t["request"]["url"].rsplit("/", 1)[0] for t in items}) == len(items)
    assert len(set(vectors().values())) == len(items)
    for t in items:
        source = t["source"]
        assert source["fee"] == "무료" and source["license"] == "이용허락범위 제한 없음"
        assert source["production_approval"] in {"자동승인", "심의승인"}
        assert source["dev_approval"] == "자동승인" and source["dev_quota"] > 0
        assert source["url"] == f"https://www.data.go.kr/data/{source['id']}/openapi.do"
        req = t["request"]
        assert req["method"] == "GET" and re.fullmatch(
            r"https://apis\.data\.go\.kr/[\w./-]+", req["url"]
        )
        schema = t["input_schema"]
        fields = schema["properties"].keys()
        assert req["aliases"].keys() <= fields and set(schema["required"]) <= fields
        params = {req["aliases"].get(k, k) for k in fields}
        assert len(params) == len(fields) and not params & req["defaults"].keys()
        assert req["key_param"].lower() == "servicekey"
        assert "servicekey" not in {k.lower() for k in params | req["defaults"].keys()}
        assert t["output_fields"] and not schema["additionalProperties"]
        spec = public_tools.spec(t["name"])
        assert not spec.needs_approval and spec.stepper is None
        model = convert_to_openai_tool(spec.tool)["function"]
        assert model["parameters"]["properties"].keys() == fields
        assert set(model["parameters"].get("required", [])) == set(schema["required"])
        assert "servicekey" not in json.dumps(model).lower()


def test_saved_queries_cover_independent_tools():
    cases = [json.loads(line) for line in QUERIES.read_text().splitlines()]
    for c in cases:
        vector = titan.validate(c["vector"])
        assert set(c["expected"]) <= catalog().keys()
        if len(c["expected"]) < 2:
            continue
        for mode in ("keyword", "titan", "hybrid"):
            hits = rank(c["query"], set(catalog()), vector=vector, mode=mode)
            assert set(c["expected"]) <= {r.tool["name"] for r in hits}
            assert len(hits) <= 5


def test_titan_request_and_response(monkeypatch):
    body = io.BytesIO(
        json.dumps({"embedding": [1.0] + [0.0] * 511, "inputTextTokenCount": 3}).encode()
    )
    client = Mock()
    client.invoke_model.return_value = {"body": body}
    monkeypatch.setattr(titan, "_client", lambda: client)
    monkeypatch.setenv("BEDROCK_PROJECT_ID", "proj_fixture")
    v, count = asyncio.run(titan.embed("날씨"))
    request = client.invoke_model.call_args.kwargs
    assert request["projectIdentifier"] == "proj_fixture"
    assert request["modelId"] == "amazon.titan-embed-text-v2:0"
    assert json.loads(request["body"]) == {
        "inputText": "날씨",
        "dimensions": 512,
        "normalize": True,
    }
    assert v[0] == 1.0 and count == 3 and body.closed
    for invalid in ([], [0] * 512, [float("nan")] * 512, ["0"] * 512):
        with pytest.raises(ValueError):
            titan.validate(invalid)


def test_greeting_and_missing_permissions_skip_titan(monkeypatch):
    embed = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(titan, "embed", embed)
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", "hybrid")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15095047")
    monkeypatch.delenv("PUBLIC_DATA_SERVICE_KEY", raising=False)
    assert not asyncio.run(public_tools.select("인천공항 주차장"))
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-only")
    for query in (" 안녕! ", "ㅎㅇ", "고마워요~", "HELLO", " "):
        assert not asyncio.run(public_tools.select(query))
    assert not asyncio.run(retrieve("기차", {"unknown"}, mode="hybrid"))
    assert (
        asyncio.run(retrieve("안녕, 인천공항 주차장", set(catalog())))[0].tool["name"]
        == "kr_icn_parking"
    )
    embed.assert_not_awaited()


def test_hybrid_only_approved_and_falls_back(monkeypatch, caplog):
    names = {"kr_icn_parking"}
    embed = AsyncMock(return_value=(vectors()["kr_icn_parking"], 3))
    monkeypatch.setattr(titan, "embed", embed)
    found = asyncio.run(retrieve("주차", names, mode="hybrid"))
    assert [m.tool["name"] for m in found] == list(names)
    embed.assert_awaited_once_with("주차")
    embed.side_effect = TimeoutError("private-contents")
    result = asyncio.run(retrieve("인천공항", names, mode="hybrid"))
    assert result == rank("인천공항", names) and result
    assert "private-contents" not in caplog.text
    with pytest.raises(TimeoutError):
        asyncio.run(retrieve("인천공항", names, mode="titan"))
