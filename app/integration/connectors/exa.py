"""Exa Auto 공개 검색. 인증 정보는 API 서버에서만 읽는다."""

import asyncio
import os

import httpx
from pydantic import BaseModel, Field

RESULT_LIMIT = 8
EXCERPT_LIMIT = 1200


class Result(BaseModel):
    url: str
    title: str | None = None
    highlights: list[str] | None = None
    publishedDate: str | None = None


class SearchResponse(BaseModel):
    results: list[Result] = Field(max_length=RESULT_LIMIT)


def enabled() -> bool:
    return bool(os.getenv("EXA_API_KEY", "").strip())


async def search(query: str) -> list[Result] | None:
    """빈 결과와 조회 실패를 구분하고 오류 본문은 모델이나 로그로 보내지 않는다."""
    try:
        async with asyncio.timeout(6), httpx.AsyncClient(trust_env=False) as client:
            response = await client.post(
                "https://api.exa.ai/search",
                headers={"x-api-key": os.environ["EXA_API_KEY"].strip()},
                json={
                    "query": query,
                    "type": "auto",
                    "numResults": RESULT_LIMIT,
                    "contents": {"highlights": {"maxCharacters": EXCERPT_LIMIT}},
                },
            )
            response.raise_for_status()
            return SearchResponse.model_validate_json(response.content).results
    except (TimeoutError, httpx.HTTPError, ValueError):
        return None
