from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.proactivity.inbox import Inbox, metadata
from app.proactivity.store import Store

NOW = datetime(2030, 4, 8, 3, tzinfo=UTC)


@pytest.fixture
def url(tmp_path):
    return f"sqlite:///{tmp_path / 'inbox.db'}"


@pytest.fixture
def open_inbox(url):
    """부를 때마다 프로그램을 다시 켠 것처럼 같은 파일을 새로 연다."""
    engines = []

    def _open(clock=lambda: NOW):
        engine = sa.create_engine(url)
        engines.append(engine)
        metadata.create_all(engine)
        return Inbox(engine, clock)

    yield _open
    for engine in engines:
        engine.dispose()


@contextmanager
def _open_db(kind, request, tmp_path):
    if kind == "sqlite":
        url, options, schema = f"sqlite:///{tmp_path / 'jobs.db'}", {}, None
    else:
        address = request.getfixturevalue("proactivity_url")
        url = sa.make_url(address).set(drivername="postgresql+psycopg")
        schema = f"proactivity_{uuid4().hex}"
        # 잠금을 잘못 기다리는 코드는 멈추지 않고 5초 뒤에 실패한다.
        settings = f"-csearch_path={schema} -clock_timeout=5000"
        options = {"connect_args": {"options": settings}}
    engines = []

    def _connect():
        engines.append(sa.create_engine(url, **options))
        if not schema:
            # 디스크에 적히기를 기다리지 않아 시험이 빨라진다. 순서와 규칙에는 영향이 없다.
            sa.event.listen(
                engines[-1], "connect", lambda conn, _: conn.execute("PRAGMA synchronous = OFF")
            )
        return engines[-1]

    created_schema = False
    try:
        if schema:
            with _connect().begin() as conn:
                conn.execute(sa.schema.CreateSchema(schema))
            created_schema = True
        metadata.create_all(_connect())
        yield _connect
    finally:
        try:
            if created_schema and engines:
                with engines[0].begin() as conn:
                    conn.execute(sa.schema.DropSchema(schema, cascade=True))
        finally:
            for engine in engines:
                engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.proactivity_db)])
def connect(request, tmp_path):
    """부를 때마다 같은 DB에 새로 연결한다. PostgreSQL은 시험마다 스키마를 새로 만들고 지운다."""
    with _open_db(request.param, request, tmp_path) as _connect:
        yield _connect


@pytest.fixture(params=[pytest.param("postgresql", marks=pytest.mark.proactivity_db)])
def pg_connect(request, tmp_path):
    """PostgreSQL 행 잠금·동시성 전용 시험을 위해 격리된 스키마에 연결한다."""
    with _open_db(request.param, request, tmp_path) as _connect:
        yield _connect


@pytest.fixture
def open_store(connect, monkeypatch):
    """부를 때마다 새로 연결한다. 표는 서버에 적용할 마이그레이션으로 만든다."""
    engine = connect()
    # alembic check가 관리 대상이 아닌 표를 지우라고 하지 않게 한다.
    metadata.drop_all(engine)
    url = engine.url
    if engine.dialect.name == "postgresql":
        with engine.connect() as conn:
            schema = conn.scalar(sa.select(sa.func.current_schema()))
        url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url.render_as_string(hide_password=False))
    command.upgrade(Config("alembic.ini"), "head")
    return lambda now=NOW: Store(connect(), lambda: now)
