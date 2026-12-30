"""공공 API 로컬 후보 검색과 저장된 합성 질문 벡터를 이용한 오프라인 비교."""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import mean

from app.integration.connectors import titan
from app.integration.tool_registry import (
    TOP_K,
    catalog,
    merge_candidates,
    rank,
    retrieve,
    vectors,
)

QUERIES = Path(__file__).resolve().parents[1] / "tests/integration/tool_queries.jsonl"
CATALOG_QUERIES = QUERIES.with_name("catalog_queries.jsonl")


def evaluate():
    names = set(catalog())
    vectors()
    for path in (QUERIES, CATALOG_QUERIES):
        cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        total = sum(len(c["expected"]) for c in cases)
        print(f"{len(cases)} queries, {total} target tools, offline")
        missed = {"keyword": [], "titan": [], "hybrid": []}
        counts = []
        for case in cases:
            vector = titan.validate(case["vector"])
            keyword = rank(case["query"], names)
            semantic = rank(case["query"], names, mode="titan", vector=vector)
            merged = merge_candidates(keyword, semantic)
            counts.append(len(merged))
            for mode, matches in (("keyword", keyword), ("titan", semantic), ("hybrid", merged)):
                found = {m.tool["name"] for m in matches}
                missed[mode].extend(sorted(set(case["expected"]) - found))
        for mode, missing in missed.items():
            k = f"{TOP_K}+{TOP_K}" if mode == "hybrid" else str(TOP_K)
            print(f"{mode} top {k}: {total - len(missing)}/{total}, missed {missing}")
        print(f"hybrid candidates: mean {mean(counts):.2f}, max {max(counts)}")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("rebuild", help="독립 전송 경로 승인 전까지 사용할 수 없습니다.")
    sub.add_parser("evaluate", help="저장된 평가용 벡터로 비교합니다. 외부 호출이 없습니다.")
    search = sub.add_parser("search", help="전체 명세에서 검색합니다. API 실행은 하지 않습니다.")
    search.add_argument("query")
    search.add_argument(
        "--mode",
        choices=["keyword", "titan", "hybrid"],
        default="keyword",
        help="keyword와 hybrid 모두 로컬 전용입니다. titan은 현재 중지 상태입니다.",
    )
    if (args := parser.parse_args()).action == "rebuild":
        parser.error("카탈로그 재생성은 전용 자격과 예산이 확인될 때까지 중지합니다.")
    elif args.action == "evaluate":
        evaluate()
    elif args.mode == "titan":
        parser.error("외부 임베딩은 중지했습니다. keyword 또는 hybrid를 사용하세요.")
    else:
        for result in await retrieve(args.query, set(catalog()), mode=args.mode):
            item = result.tool
            print(item["name"], item["description"], item["source"]["url"])


if __name__ == "__main__":
    asyncio.run(main())
