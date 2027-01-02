"""공공 API 후보 검색. 서비스 사용 권한과 LLM의 최종 도구 선택은 별개다."""

import asyncio
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import cache
from itertools import zip_longest
from pathlib import Path
from typing import Literal

from app.contracts.tool_embedding import ToolTopic
from app.integration.connectors import titan

CATALOG = Path(__file__).with_name("catalog")
VECTORS = CATALOG / "titan-v2-512.jsonl"
TOP_K = 3
Mode = Literal["keyword", "titan", "hybrid"]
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


# 원본 명세가 보내던 페이지와 건수 쌍만 허용한다. 건수는 모델이 바꿀 수 없다.
_PAGE_FIELDS = {
    "pageNo": "numOfRows",
    "pageIndex": "pageUnit",
    "currentPage": "perPage",
    "Page": "Size",
    "PAGE": "PG_SZ",
    "page": "perPage",
}


def _expose_page(item: dict) -> None:
    req = item["request"]
    if req["method"] != "GET":
        return
    defaults = req["defaults"]
    for key, size in _PAGE_FIELDS.items():
        if defaults.get(key) == "1" and defaults.get(size) == "5":
            item["input_schema"]["properties"]["page"] = {
                "type": "integer",
                "minimum": 1,
                "default": int(defaults.pop(key)),
                "description": "조회할 페이지 번호. 생략하면 1, 한 번에 최대 5건",
            }
            req["aliases"]["page"] = key
            return


@cache
def catalog() -> dict[str, dict]:
    index = {}
    with (CATALOG / "tools.jsonl").open(encoding="utf-8") as lines:
        for item in map(json.loads, lines):
            if item["name"] in index:
                raise ValueError("중복 도구 이름")
            _expose_page(item)
            index[item["name"]] = item
    return index


@cache
def vectors() -> dict[str, tuple[float, ...]]:
    index = {}
    tools = catalog()
    with VECTORS.open(encoding="utf-8") as lines:
        for row in map(json.loads, lines):
            name = row["name"]
            if name in index or name not in tools or row["digest"] != digest(tools[name]):
                raise ValueError("도구와 임베딩이 일치하지 않습니다.")
            index[name] = titan.validate(row["vector"])
    if index.keys() != tools.keys():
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
    mode: Literal["keyword", "titan"] = "keyword",
    limit: int = TOP_K,
) -> list[Match]:
    """승인된 도구 안에서 한 가지 기준으로 순위를 매긴다."""
    if skip_search(query) or not names:
        return []
    if mode not in ("keyword", "titan") or not 1 <= limit <= 20:
        raise ValueError("잘못된 검색 방식 또는 후보 수")
    available = sorted(catalog().keys() & names)
    scores = Counter()
    if mode == "keyword":
        for term in terms(query):
            scores.update(_inverted().get(term, {}))
    else:
        if vector is None:
            raise ValueError("Titan 검색에는 질문 벡터가 필요합니다.")
        vectors_by_name = vectors()
        for name in available:
            scores[name] = math.sumprod(vector, vectors_by_name[name])
    positive = [name for name in available if scores[name] > 0]
    positive.sort(key=scores.__getitem__, reverse=True)
    return [Match(catalog()[name], scores[name]) for name in positive[:limit]]


def merge_candidates(keyword: list[Match], semantic: list[Match]) -> list[Match]:
    """각 검색의 상위 3개를 순위별로 번갈아 넣고 같은 도구의 첫 등장만 남긴다."""
    unique = {}
    for pair in zip_longest(keyword[:TOP_K], semantic[:TOP_K]):
        for match in pair:
            if match is not None:
                unique.setdefault(match.tool["name"], match)
    return list(unique.values())


# 업무 전체가 일치할 때만 고정된 공개 분류를 사용한다. 문장 일부를 떼거나 원문을 자르지 않는다.
_PUBLIC_TASKS = {
    "시외버스 시간표": ToolTopic.INTERCITY,
    "시외버스 시간표 알려줘": ToolTopic.INTERCITY,
    "intercity bus timetable": ToolTopic.INTERCITY,
    "고속버스 시간표": ToolTopic.EXPRESS,
    "고속버스 시간표 알려줘": ToolTopic.EXPRESS,
    "express bus timetable": ToolTopic.EXPRESS,
    "인천공항 주차 현황": ToolTopic.PARKING,
    "인천공항 주차 현황 알려줘": ToolTopic.PARKING,
    "icn parking availability": ToolTopic.PARKING,
}
_CATEGORY = {
    ToolTopic.INTERCITY: "교통",
    ToolTopic.EXPRESS: "교통",
    ToolTopic.PARKING: "공항",
}


def public_topic(query: str) -> ToolTopic | None:
    """등록한 문구만 해석한다. 출처나 송신 권한은 이 결과로 추론하지 않는다."""
    return _PUBLIC_TASKS.get(query.strip(" ").lower())


def _local_terms(query: str) -> str:
    """카탈로그의 표현과 다른 일상어를 내부 검색에서만 보완한다."""
    words = []
    if "캐리어" in query or "수화물" in query:
        words.append("수하물")
    if re.search(r"[0-9]번\s*버스", query):
        words.append("시내버스 노선")
    return " ".join(words)


async def retrieve(query: str, names: set[str], *, mode: Mode = "hybrid") -> list[Match]:
    """실행 경로는 로컬 검색만 쓴다. 저장 벡터의 비교는 rank로 따로 한다."""
    available = names & catalog().keys()
    if skip_search(query) or not available or mode == "titan":
        return []
    if mode not in ("keyword", "hybrid"):
        raise ValueError("잘못된 검색 방식")
    keyword = await asyncio.to_thread(rank, query, available)
    if mode == "keyword":
        return keyword
    topic = public_topic(query)
    if topic is None:
        if extra := _local_terms(query):
            return merge_candidates(keyword, await asyncio.to_thread(rank, extra, available))
        return keyword
    category = _CATEGORY[topic]
    eligible = {name for name in available if catalog()[name]["category"] == category}
    if not eligible or any(m.tool["name"] in eligible for m in keyword):
        return keyword
    return merge_candidates(keyword, await asyncio.to_thread(rank, topic.value, eligible))
