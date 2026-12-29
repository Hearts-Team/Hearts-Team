"""서울 리전의 Amazon Titan Text Embeddings V2. 응답과 질문 본문은 기록하지 않는다."""

import asyncio
import json
import math
import os
from contextlib import closing
from functools import lru_cache

import boto3
from botocore.config import Config

from app.core.bedrock_limiter import shared_limiter
from app.core.run_access import require_access

MODEL_ID = "amazon.titan-embed-text-v2:0"
REGION = "ap-northeast-2"
DIMENSIONS = 512


@lru_cache(maxsize=1)
def _client():
    return boto3.client(
        "bedrock-runtime",
        region_name=REGION,
        config=Config(connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 1}),
    )


def validate(vector: list[float]) -> tuple[float, ...]:
    if (
        not isinstance(vector, list)
        or len(vector) != DIMENSIONS
        or not all(type(v) in (int, float) for v in vector)
        or not math.isclose(math.hypot(*vector), 1, abs_tol=1e-4)
    ):
        raise ValueError("정규화된 Titan 512차원 벡터가 필요합니다.")
    return tuple(vector)


def _invoke(text: str) -> tuple[tuple[float, ...], int]:
    project = os.getenv("BEDROCK_PROJECT_ID", "").strip()
    response = _client().invoke_model(
        modelId=MODEL_ID,
        contentType="application/json",
        accept="application/json",
        body=json.dumps({"inputText": text, "dimensions": DIMENSIONS, "normalize": True}),
        **({"projectIdentifier": project} if project else {}),
    )
    with closing(response["body"]) as stream:
        data = json.load(stream)
    return validate(data["embedding"]), data["inputTextTokenCount"]


async def embed(text: str) -> tuple[tuple[float, ...], int]:
    async with shared_limiter().request(MODEL_ID) as wait:
        await require_access()
        return await wait(asyncio.to_thread(_invoke, text))
