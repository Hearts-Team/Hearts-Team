"""외부 합성 API는 요청을 직렬화한 뒤 네트워크 경계에서 대체한다."""

from unittest.mock import AsyncMock

import httpx
import pytest


@pytest.fixture
def elevenlabs(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    send = AsyncMock(side_effect=lambda request: httpx.Response(200, content=b"\x11\x22"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return send
