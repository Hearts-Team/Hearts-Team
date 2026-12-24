"""공공 API 후보 검색, 실제 임베딩 생성과 합성 질문을 이용한 오프라인 비교."""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile

from app.integration.connectors import titan
from app.integration.tool_registry import (
    TOP_K,
    VECTORS,
    catalog,
    digest,
    document,
    merge_candidates,
    rank,
    retrieve,
    vectors,
)

QUERIES = Path(__file__).resolve().parents[1] / "tests/integration/tool_queries.jsonl"
CATALOG_QUERIES = QUERIES.with_name("catalog_queries.jsonl")


def compact(data) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def rebuild():
    # 전체 요청이 성공해야 기존 파일을 교체한다.
    lines = []
    tokens = 0
    for name, item in catalog().items():
        vector, used = await titan.embed(document(item))
        tokens += used
        row = dict(
            name=name, digest=digest(item), tokens=used, vector=[round(v, 7) for v in vector]
        )
        lines.append(compact(row))
    with NamedTemporaryFile("w", dir=VECTORS.parent, encoding="utf-8", delete=False) as f:
        f.write("\n".join(lines) + "\n")
    Path(f.name).replace(VECTORS)
    print(f"{len(lines)} tools, {tokens} input tokens")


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
    sub.add_parser(
        "rebuild", help="모든 도구를 서울 Titan으로 임베딩합니다. AWS 요금이 발생합니다."
    )
    sub.add_parser("evaluate", help="저장된 평가용 벡터로 비교합니다. 외부 호출이 없습니다.")
    search = sub.add_parser("search", help="전체 명세에서 검색합니다. API 실행은 하지 않습니다.")
    search.add_argument("query")
    search.add_argument(
        "--mode",
        choices=["keyword", "titan", "hybrid"],
        default="keyword",
        help="기본 keyword는 오프라인입니다. titan과 hybrid는 AWS 요금이 발생합니다.",
    )
    if (args := parser.parse_args()).action == "rebuild":
        await rebuild()
    elif args.action == "evaluate":
        evaluate()
    else:
        for result in await retrieve(args.query, set(catalog()), mode=args.mode):
            item = result.tool
            print(item["name"], item["description"], item["source"]["url"])


if __name__ == "__main__":
    asyncio.run(main())
