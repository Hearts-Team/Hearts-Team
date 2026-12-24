"""한 번의 공개 조회에 서버가 선택한 검색 제공자 하나만 사용한다."""

import asyncio
import os
from typing import Literal

import httpx
from pydantic import BaseModel, Field

RESULT_LIMIT = 8
EXCERPT_LIMIT = 1200


class Result(BaseModel):
    url: str
    title: str | None = None
    excerpt: str = ""
    date: str | None = None


class _ExaResult(BaseModel):
    url: str
    title: str | None = None
    highlights: list[str] | None = None
    publishedDate: str | None = None


class _ExaResponse(BaseModel):
    results: list[_ExaResult] = Field(max_length=RESULT_LIMIT)


class _TavilyResult(Result):
    excerpt: str = Field(default="", alias="content")
    date: str | None = Field(default=None, alias="published_date")


class _TavilyResponse(BaseModel):
    results: list[_TavilyResult] = Field(max_length=RESULT_LIMIT)


def provider() -> Literal["tavily", "exa"] | None:
    """명시한 제공자의 키가 없으면 다른 제공자에게 요청을 보내지 않는다."""
    selected = os.getenv("WEB_SEARCH_PROVIDER", "").strip().lower()
    if selected in ("", "tavily") and os.getenv("TAVILY_API_KEY", "").strip():
        return "tavily"
    if selected in ("", "exa") and os.getenv("EXA_API_KEY", "").strip():
        return "exa"
    return None


async def search(query: str) -> list[Result] | None:
    """빈 결과와 조회 실패를 구분하고 오류 본문은 모델이나 로그로 보내지 않는다."""
    selected = provider()
    if selected is None:
        return None

    if selected == "tavily":
        url = "https://api.tavily.com/search"
        headers = {"Authorization": "Bearer " + os.environ["TAVILY_API_KEY"].strip()}
        payload = {
            "query": query,
            "search_depth": "advanced",
            "max_results": RESULT_LIMIT,
            "chunks_per_source": 2,
            "include_published_date": True,
            "include_answer": False,
            "include_raw_content": False,
        }
        if any("가" <= char <= "힣" for char in query):
            payload["language"] = "ko"
    else:
        url = "https://api.exa.ai/search"
        headers = {"x-api-key": os.environ["EXA_API_KEY"].strip()}
        payload = {
            "query": query,
            "type": "auto",
            "numResults": RESULT_LIMIT,
            "contents": {"highlights": {"maxCharacters": EXCERPT_LIMIT}},
        }

    try:
        async with asyncio.timeout(6), httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            if selected == "tavily":
                return _TavilyResponse.model_validate_json(response.content).results
            results = _ExaResponse.model_validate_json(response.content).results
            return [
                Result(
                    url=item.url,
                    title=item.title,
                    excerpt=" ".join(item.highlights or []),
                    date=item.publishedDate,
                )
                for item in results
            ]
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
