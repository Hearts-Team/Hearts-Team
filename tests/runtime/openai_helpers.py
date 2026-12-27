"""OpenAI SDK가 만든 요청을 네트워크 직전에서 받아 가상 응답을 돌려준다."""

import asyncio
import json
from contextlib import contextmanager
from functools import partial
from uuid import uuid4

import httpx
import pytest

from app.core import llm

from .api_helpers import local_client


@contextmanager
def mock_openai(monkeypatch, send):
    local = httpx.AsyncClient(transport=httpx.MockTransport(send))
    monkeypatch.setattr(llm, "_LimitedOpenAI", partial(llm._LimitedOpenAI, http_async_client=local))
    try:
        yield
    finally:
        asyncio.run(local.aclose())


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("HEARTS_MAIN_MODEL", raising=False)
    monkeypatch.delenv("BEDROCK_PROJECT_ID", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    with local_client() as client:
        yield client


@pytest.fixture
def api(monkeypatch):
    sent, responses = [], []

    async def send(request):
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["Authorization"] == "Bearer offline-test"
        sent.append(json.loads(request.content))
        return httpx.Response(request=request, **responses.pop(0))

    with mock_openai(monkeypatch, send):
        yield sent, responses


def response(*output, **kwargs):
    return {
        "status_code": 200,
        "json": {
            "id": f"resp_{uuid4().hex}",
            "object": "response",
            "created_at": 1,
            "model": "gpt-6.1-terra",
            "status": "completed",
            "output": list(output),
            "usage": {
                "input_tokens": 12,
                "output_tokens": 4,
                "total_tokens": 16,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
            **kwargs,
        },
    }


def call(name, **args):
    return {
        "type": "function_call",
        "name": name,
        "arguments": json.dumps(args),
        "call_id": "call_1",
        "id": "fc_1",
        "status": "completed",
    }


def message(text):
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
