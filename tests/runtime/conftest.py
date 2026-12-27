"""Runtime 시험에서 쓰는 외부 합성 대역과 제안 확인 기록의 정리."""

import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from psycopg import AsyncConnection

from app.runtime import check_store, checkpoint


@pytest.fixture
def elevenlabs(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-only")
    send = AsyncMock(side_effect=lambda request: httpx.Response(200, content=b"\x11\x22"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return send


@pytest.fixture
def check_records(request, monkeypatch):
    """재접속·강제 종료 시험이 끝난 뒤 이 시험이 새로 만든 PostgreSQL 행만 지운다."""
    if request.node.get_closest_marker("runtime_db") is None:
        yield
        return

    database = os.environ["HEARTS_TEST_DATABASE_URL"]
    created = set()
    put = check_store._Rows.put

    async def track(rows, namespace, key, *args, **kwargs):
        await put(rows, namespace, key, *args, **kwargs)
        if isinstance(rows.db, AsyncConnection) and not kwargs.get("update"):
            created.add((namespace, key))

    async def cleanup():
        async with checkpoint.open_storage() as storage:
            assert isinstance(storage.store, checkpoint.RuntimeStore)
            for namespace, key in created:
                if namespace == checkpoint.RUNS:
                    await storage.saver.adelete_thread(key)
                await storage.store.adelete(namespace, key)

    monkeypatch.setattr(check_store._Rows, "put", track)
    yield
    if created:
        monkeypatch.setenv("RUNTIME_DATABASE_URL", database)
        asyncio.run(cleanup())
