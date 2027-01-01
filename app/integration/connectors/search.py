"""공개 검색은 기본으로 Tavily를 사용하고 호출 실패 시 Exa로 한 번 재시도한다."""

import asyncio
import os
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.core.http import direct_transport

from ._api import ApiAttempt

RESULT_LIMIT = 8
EXCERPT_LIMIT = 1200
Provider = Literal["tavily", "exa"]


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


def provider() -> Provider | None:
    """첫 요청을 보낼 제공자를 고른다. 명시한 제공자의 키가 없으면 검색을 끈다."""
    selected = os.getenv("WEB_SEARCH_PROVIDER", "").strip().lower()
    if selected in ("", "tavily") and os.getenv("TAVILY_API_KEY", "").strip():
        return "tavily"
    if selected in ("", "exa") and os.getenv("EXA_API_KEY", "").strip():
        return "exa"
    return None


async def search(query: str) -> list[Result] | None:
    """빈 결과는 정상 응답이다. Tavily 호출 자체가 실패한 경우에만 Exa를 시도한다."""
    selected = provider()
    if selected is None:
        return None
    results = await _request(selected, query)
    if results is None and selected == "tavily" and os.getenv("EXA_API_KEY", "").strip():
        return await _request("exa", query)
    return results


async def _request(selected: Provider, query: str) -> list[Result] | None:
    """제공자별 요청을 독립적으로 구성하고 오류 본문은 모델이나 로그로 보내지 않는다."""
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
        with ApiAttempt(selected, "search") as attempt:
            async with (
                asyncio.timeout(6) as deadline,
                httpx.AsyncClient(transport=direct_transport(), trust_env=False) as client,
            ):
                with attempt.response_wait(deadline):
                    response = await client.post(url, headers=headers, json=payload)
                    attempt.http_status = response.status_code
                response.raise_for_status()
                schema = _TavilyResponse if selected == "tavily" else _ExaResponse
                try:
                    parsed = schema.model_validate_json(response.content)
                except ValidationError as exc:
                    for error in exc.errors():
                        data = error.get("input")
                        if isinstance(data, dict) and "error" in data:
                            attempt.reason = "provider_error"
                            break
                    raise
                attempt.empty = not parsed.results
                if isinstance(parsed, _TavilyResponse):
                    return parsed.results
                return [
                    Result(
                        url=item.url,
                        title=item.title,
                        excerpt=" ".join(item.highlights or []),
                        date=item.publishedDate,
                    )
                    for item in parsed.results
                ]
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
