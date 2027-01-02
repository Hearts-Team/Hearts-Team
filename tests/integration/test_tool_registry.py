"""카탈로그와 실제로 생성해 보관한 Titan 벡터의 오프라인 검사."""

import asyncio
import json
import re
from unittest.mock import Mock

import pytest
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.contracts.tool_embedding import ToolTopic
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


def test_saved_candidates_keep_first_occurrence_without_backfill():
    names = set(catalog())
    query = "용인에서 커트 잘하는 미용실 찾아줘"
    vector = tuple(json.loads(QUERIES.read_text().splitlines()[0])["vector"])
    results = merge_candidates(rank(query, names), rank(query, names, mode="titan", vector=vector))
    assert [m.tool["name"] for m in results] == [
        "kr_nearby_shops",
        "kr_yongin_tourism",
        "kr_salons",
        "kr_daegu_market_toilets",
    ]


def test_vector_file_checks_every_row_and_requires_all_tools(monkeypatch, tmp_path):
    path = tmp_path / "vectors.jsonl"
    with tool_registry.VECTORS.open(encoding="utf-8") as source:
        row = next(source)
    monkeypatch.setattr(tool_registry, "VECTORS", path)
    # 캐시된 실제 카탈로그는 유지하고 임시 파일만 다시 읽는다.
    path.write_text(row + row, encoding="utf-8")
    with pytest.raises(ValueError, match="일치하지 않습니다"):
        vectors.__wrapped__()
    path.write_text(row, encoding="utf-8")
    with pytest.raises(ValueError, match="누락"):
        vectors.__wrapped__()


def test_only_valid_catalog_vectors_are_loaded():
    vector = [1.0] + [0.0] * 511
    assert titan.validate(vector) == tuple(vector)
    for invalid in ([], [0] * 512, [float("nan")] * 512, ["0"] * 512, [True] + vector[1:]):
        with pytest.raises(ValueError):
            titan.validate(invalid)


def test_greeting_and_missing_permissions_skip_titan(monkeypatch):
    client = Mock(side_effect=AssertionError)
    monkeypatch.setattr("boto3.client", client)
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
    client.assert_not_called()


@pytest.mark.parametrize("setting", ["hybrid", "keyword", "unknown", ""])
def test_product_search_stays_local_even_for_public_tasks(monkeypatch, setting):
    client = Mock(side_effect=AssertionError)
    monkeypatch.setattr("boto3.client", client)
    monkeypatch.setenv("PUBLIC_DATA_SEARCH", setting)
    monkeypatch.setenv("PUBLIC_DATA_SERVICE_KEY", "fixture-only")
    monkeypatch.setenv("PUBLIC_DATA_API_IDS", "15095047")
    for query in ("인천공항 주차장 가상개인메모", "인천공항 주차 현황 알려줘"):
        found = asyncio.run(public_tools.select(query))
        assert [s.tool.name for s in found] == ["kr_icn_parking"]
    # 등록한 다른 표현으로 찾더라도 외부 모델은 열지 않는다.
    found = asyncio.run(public_tools.select("ICN parking availability"))
    assert [s.tool.name for s in found] == (["kr_icn_parking"] if setting in ("", "hybrid") else [])
    assert not asyncio.run(retrieve("인천공항 주차장", {"kr_icn_parking"}, mode="titan"))
    client.assert_not_called()


@pytest.mark.parametrize(
    "query, topic",
    [
        (" intercity BUS timetable ", ToolTopic.INTERCITY),
        ("고속버스 시간표 알려줘", ToolTopic.EXPRESS),
        ("ICN parking availability", ToolTopic.PARKING),
        ("시외버스 시간표 말고 고속버스", None),
        ("집 근처 시외버스 시간표", None),
        ("시외버스 시간표\n추가 답변 가상예약번호", None),
        ("ICN parking availability https://example.invalid/private", None),
        ("intercity bus timetable" + " " * 1000 + "except Sunday", None),
    ],
)
def test_public_topic_requires_the_entire_query(query, topic):
    assert tool_registry.public_topic(query) is topic


@pytest.mark.parametrize("args", [["search", "가상개인메모", "--mode", "titan"], ["rebuild"]])
def test_cli_cannot_open_an_external_embedding(monkeypatch, capsys, args):
    from tools import public_catalog

    client = Mock(side_effect=AssertionError)
    monkeypatch.setattr("boto3.client", client)
    monkeypatch.setattr("sys.argv", ["public_catalog", *args])
    with pytest.raises(SystemExit) as exit_info:
        asyncio.run(public_catalog.main())
    assert exit_info.value.code == 2
    assert "가상개인메모" not in capsys.readouterr().err
    client.assert_not_called()
