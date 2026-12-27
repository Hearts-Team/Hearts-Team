"""Runtime 공통 픽스처와 제안 확인 시험의 저장 기록 정리."""

import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest
from psycopg import AsyncConnection

from app.runtime import check_store, checkpoint

from .api_helpers import local_client, shared_proxy
from .openai_helpers import api as api
from .run_helpers import reopen as reopen


@pytest.fixture
def client():
    with local_client() as client:
        yield client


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


@pytest.fixture
def budget_path(tmp_path, monkeypatch):
    path = tmp_path / "budget.sqlite"
    monkeypatch.setenv("HEARTS_LLM_BUDGET_PATH", str(path))
    return path


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setenv("DEVELOPER_KEYS_ADMIN", "dev1")
    monkeypatch.delenv("DEVELOPER_KEYS_DATABASE_URL", raising=False)
    return shared_proxy(monkeypatch)


@pytest.fixture
def engine(monkeypatch, tmp_path):
    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    url = f"sqlite:///{tmp_path}/keys.db"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = sa.create_engine(url)
    monkeypatch.setattr("app.playground.key_database", lambda: store)
    try:
        yield store
    finally:
        store.dispose()
