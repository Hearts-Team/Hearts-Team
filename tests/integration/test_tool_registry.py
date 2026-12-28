"""카탈로그와 실제로 생성해 보관한 Titan 벡터의 오프라인 검사."""

import asyncio
import io
import json
import re
from threading import Barrier
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.integration import public_tools, tool_registry
from app.integration.connectors import titan
from app.integration.tool_registry import catalog, merge_candidates, rank, retrieve, vectors
from tools.public_catalog import CATALOG_QUERIES, QUERIES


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
        if source["id"] in {"15113968", "15098547", "15081808"}:
            assert req["method"] == ("POST" if source["id"] == "15081808" else "GET")
            assert re.fullmatch(r"https://api\.odcloud\.kr/api/[\w./-]+", req["url"])
        else:
            assert req["method"] == "GET"
            assert re.fullmatch(r"https://apis\.data\.go\.kr/[\w./-]+", req["url"])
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


@pytest.mark.parametrize("path", [QUERIES, CATALOG_QUERIES])
def test_saved_queries_include_both_top_threes(path):
    cases = [json.loads(line) for line in path.read_text().splitlines()]
    names = set(catalog())
    if path == CATALOG_QUERIES:
        assert {c["expected"][0] for c in cases} == names
    for c in cases:
        vector = titan.validate(c["vector"])
        assert set(c["expected"]) <= names
        keyword = rank(c["query"], names)
        semantic = rank(c["query"], names, vector=vector, mode="titan")
        merged = merge_candidates(keyword, semantic)
        found = {m.tool["name"] for m in merged}
        assert len(keyword) <= 3 and len(semantic) <= 3
        assert len(merged) == len(found) <= 6
        assert found == {m.tool["name"] for m in keyword + semantic}
        if len(c["expected"]) > 1:
            assert set(c["expected"]) <= found


def test_tied_candidates_are_cut_by_approved_name(monkeypatch):
    first, second, third, denied = sorted(catalog())[:4]
    scores = {third: 1, second: 1, first: 1, denied: 2}
    monkeypatch.setattr(tool_registry, "_inverted", lambda: {"공항": scores})
    found = rank("공항", {second, third, first}, limit=2)
    assert [m.tool["name"] for m in found] == [first, second]


def test_parallel_retrieval_keeps_first_occurrence_without_backfill(monkeypatch):
    rendezvous = Barrier(2, timeout=3)
    names = set(catalog())
    query = "용인에서 커트 잘하는 미용실 찾아줘"
    vector = tuple(json.loads(QUERIES.read_text().splitlines()[0])["vector"])

    def synchronized_rank(*args, **kwargs):
        if kwargs["mode"] == "keyword":
            rendezvous.wait()
        return rank(*args, **kwargs)

    async def embed(text):
        assert text == query
        await asyncio.to_thread(rendezvous.wait)
        return vector, 1

    monkeypatch.setattr(tool_registry, "rank", synchronized_rank)
    monkeypatch.setattr(titan, "embed", embed)
    results = asyncio.run(retrieve(query, names))
    assert [m.tool["name"] for m in results] == [
        "kr_nearby_shops",
        "kr_yongin_tourism",
        "kr_salons",
        "kr_daegu_market_toilets",
    ]


def test_empty_keyword_results_keep_semantic_candidates(monkeypatch):
    names = {"kr_salons"}
    embed = AsyncMock(return_value=(vectors()["kr_salons"], 1))
    monkeypatch.setattr(titan, "embed", embed)
    assert not rank("털", names)
    result = asyncio.run(retrieve("털", names))
    assert [m.tool["name"] for m in result] == ["kr_salons"]
    embed.assert_awaited_once_with("털")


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
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "unknown,kr_icn_parking")
    assert not asyncio.run(public_tools.select("인천공항 주차장"))
    assert not asyncio.run(retrieve("기차", {"unknown"}, mode="hybrid"))
    assert (
        asyncio.run(retrieve("안녕, 인천공항 주차장", set(catalog()), mode="keyword"))[0].tool[
            "name"
        ]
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
    result = asyncio.run(retrieve("인천공항", set(catalog()), mode="hybrid"))
    assert result == rank("인천공항", set(catalog())) and len(result) == 3
    assert "private-contents" not in caplog.text
    with pytest.raises(TimeoutError):
        asyncio.run(retrieve("인천공항", names, mode="titan"))
