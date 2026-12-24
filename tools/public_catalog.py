"""공공 API 후보 검색, 실제 임베딩 생성과 합성 질문을 이용한 오프라인 비교."""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile
from time import perf_counter

from app.integration.connectors import titan
from app.integration.tool_registry import (
    VECTORS,
    catalog,
    digest,
    document,
    rank,
    retrieve,
    vectors,
)

QUERIES = Path(__file__).resolve().parents[1] / "tests/integration/tool_queries.jsonl"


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
    cases = [json.loads(line) for line in QUERIES.read_text(encoding="utf-8").splitlines()]
    names = set(catalog())
    vectors()
    total = sum(len(c["expected"]) for c in cases)
    print(f"{len(cases)} queries, {total} target tools, local ranking only")
    for mode in ("keyword", "titan", "hybrid"):
        hits = {1: 0, 3: 0, 5: 0}
        times = []
        missed = []
        for c in cases:
            vector = titan.validate(c["vector"])
            start = perf_counter()
            matches = rank(c["query"], names, mode=mode, vector=vector)
            times.append((perf_counter() - start) * 1000)
            found = [m.tool["name"] for m in matches]
            for k in hits:
                hits[k] += len(set(c["expected"]) & set(found[:k]))
            missed.extend(sorted(set(c["expected"]) - set(found)))
        print(f"{mode}: hits@k {hits}, median {median(times):.3f} ms, missed@5 {missed}")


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
        help="titan과 hybrid는 AWS로 질문을 보내며 요금이 발생합니다.",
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
