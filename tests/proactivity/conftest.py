from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from app.proactivity.inbox import Inbox, metadata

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
