"""공공 API 후보 검색. 서비스 사용 권한과 LLM의 최종 도구 선택은 별개다."""

import asyncio
import hashlib
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError

from app.integration.connectors import titan

CATALOG = Path(__file__).with_name("catalog")
VECTORS = CATALOG / "titan-v2-512.jsonl"
Mode = Literal["keyword", "titan", "hybrid"]
logger = logging.getLogger(__name__)
_SOCIAL = re.compile(
    r"(안녕|안녕하세요|안녕하십니까|하이|ㅎㅇ|반가워요?|고마워요?|감사합니다|감사|ㄱㅅ|"
    r"hi|hello|thanks|thank you|ㅋㅋ+|ㅎㅎ+)[.!?~…ㅋㅎ\s]*",
    re.I,
)


def skip_search(query: str) -> bool:
    return not query.strip() or bool(_SOCIAL.fullmatch(query.strip()))


def document(tool: dict) -> str:
    return f"{tool['category']} {tool['description']}. {tool['example']}"


def digest(tool: dict) -> str:
    return hashlib.sha256(document(tool).encode()).hexdigest()


def terms(text: str) -> Counter[str]:
    # 조사나 띄어쓰기에 덜 민감하도록 두 글자씩 자른다.
    compact = "".join(re.findall(r"[가-힣a-z0-9]+", text.casefold()))
    return Counter(compact[i : i + 2] for i in range(len(compact) - 1))


@dataclass(frozen=True)
class Match:
    tool: dict
    score: float


@cache
def catalog() -> dict[str, dict]:
    index = {}
    for line in (CATALOG / "tools.jsonl").read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        if item["name"] in index:
            raise ValueError("중복 도구 이름")
        index[item["name"]] = item
    return index


@cache
def vectors() -> dict[str, tuple[float, ...]]:
    index = {}
    for line in VECTORS.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        name = row["name"]
        if name in index or name not in catalog() or row["digest"] != digest(catalog()[name]):
            raise ValueError("도구와 임베딩이 일치하지 않습니다.")
        index[name] = titan.validate(row["vector"])
    if index.keys() != catalog().keys():
        raise ValueError("도구 임베딩 누락")
    return index


@cache
def _inverted():
    documents = {name: terms(document(t)) for name, t in catalog().items()}
    avg_len = sum(d.total() for d in documents.values()) / len(documents)
    df = Counter(term for doc in documents.values() for term in doc)
    index = {}
    for name, doc in documents.items():
        length = 0.25 + 0.75 * doc.total() / avg_len
        for term, freq in doc.items():
            idf = math.log((len(documents) + 1) / (df[term] + 0.5))
            index.setdefault(term, {})[name] = idf * (freq * 2.2) / (freq + 1.2 * length)
    return index


def rank(
    query: str,
    names: set[str],
    *,
    vector: tuple[float, ...] | None = None,
    mode: Mode = "keyword",
    limit: int = 5,
) -> list[Match]:
    """결과는 실행 후보일 뿐이다. 먼저 호출 권한을 받은 도구로 한정한다."""
    if skip_search(query) or not names:
        return []
    if mode not in ("keyword", "hybrid", "titan") or not 1 <= limit <= 20:
        raise ValueError("잘못된 검색 방식 또는 후보 수")
    if mode == "titan" and vector is None:
        raise ValueError("Titan 검색에는 질문 벡터가 필요합니다.")
    available = sorted(catalog().keys() & names)
    scores = Counter()
    if mode != "titan":
        for term in terms(query):
            scores.update(_inverted().get(term, {}))
    if mode != "keyword" and vector is not None:
        vectors_by_name = vectors()
        for name in available:
            similarity = math.sumprod(vector, vectors_by_name[name])
            if mode == "titan":
                scores[name] = similarity
            elif similarity >= 0.20:
                # 혼합 검색은 유사도 0.2에 드문 키워드 1개 수준의 가중치를 부여한다.
                scores[name] += 20 * similarity
    results = [Match(catalog()[k], scores[k]) for k in available if scores[k] > 0]
    return sorted(results, key=lambda m: -m.score)[:limit]


async def retrieve(
    query: str, names: set[str], *, mode: Mode = "keyword", limit: int = 5
) -> list[Match]:
    if skip_search(query) or not (names & catalog().keys()):
        return []
    if mode not in ("keyword", "hybrid", "titan") or not 1 <= limit <= 20:
        raise ValueError("잘못된 검색 방식 또는 후보 수")
    vector = None
    if mode != "keyword":
        try:
            async with asyncio.timeout(2):
                vector, _ = await titan.embed(query[:1000])
        except (
            BotoCoreError,
            ClientError,
            TimeoutError,
            ValueError,
            OSError,
            KeyError,
            TypeError,
        ) as exc:
            if mode == "titan":
                raise
            logger.warning("Titan 호출 실패, 키워드로 검색 (%s)", type(exc).__name__)
    return rank(query, names, vector=vector, mode=mode, limit=limit)
