"""Runtime 공통 픽스처와 제안 확인 시험의 저장 기록 정리."""

import asyncio
import copy
import inspect
import os
import shutil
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


@pytest.fixture(scope="session")
def _keys_template(tmp_path_factory):
    from alembic import command
    from alembic.config import Config

    template = tmp_path_factory.mktemp("keys") / "template.db"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{template}")
        command.upgrade(Config("alembic.ini"), "head")
    return template


@pytest.fixture(scope="session")
def _reuse_schema():
    """라우터 구성이 같은 앱은 처음 만든 API 명세를 함께 쓴다. 구성이 다르면 실제로 만든다."""
    from fastapi.routing import APIRoute, iter_route_contexts

    from app.developer_openapi import developer_schema

    built = {}

    def source(route):
        # 앱을 만들 때마다 라우트와 내부 함수를 새로 등록해도 코드 객체는 같다.
        code = getattr(route.endpoint, "__code__", route.endpoint)
        shown = (
            inspect.signature(route.endpoint),
            route.status_code,
            route.tags,
            route.summary,
            route.description,
            route.responses,
            route.response_description,
            route.openapi_extra,
            route.deprecated,
            route.operation_id,
            route.include_in_schema,
        )
        depends = tuple(id(each.dependency) for each in route.dependencies)
        return id(code), id(route.response_model), depends, repr(shown)

    def schema(api):
        # FastAPI의 OpenAPI 생성과 같은 대상만 비교한다. WebSocket에는 HTTP 메서드가 없다.
        key = tuple(
            (route.path_format, frozenset(route.methods), source(route))
            for route in iter_route_contexts(api.routes)
            if isinstance(route.original_route, APIRoute)
        )
        if key not in built:
            # id가 다른 객체에 다시 쓰이지 않도록 라우터도 보관한다.
            built[key] = api, developer_schema(api)
        return copy.deepcopy(built[key][1])

    return schema


@pytest.fixture
def engine(monkeypatch, tmp_path, _keys_template, _reuse_schema):
    import sqlalchemy as sa

    # 표를 지우는 시험도 있어 마이그레이션이 끝난 빈 DB만 복사한다.
    path = shutil.copyfile(_keys_template, tmp_path / "keys.db")
    url = f"sqlite:///{path}"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    store = sa.create_engine(url)
    monkeypatch.setattr("app.playground.key_database", lambda: store)
    monkeypatch.setattr("app.playground.developer_schema", _reuse_schema)
    try:
        yield store
    finally:
        store.dispose()
