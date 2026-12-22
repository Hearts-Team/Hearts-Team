"""개발자 키 전용 PostgreSQL 연결. API에는 제한된 계정의 접속 정보만 전달한다."""

import os

from sqlalchemy import Engine, create_engine


def key_database() -> Engine | None:
    url = os.getenv("DEVELOPER_KEYS_DATABASE_URL", "").strip()
    if not url:
        return None
    if not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("개발자 키 DB에는 postgresql+psycopg 형식의 주소가 필요합니다.")
    return create_engine(
        url,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=0,
        pool_timeout=3,
        connect_args={"connect_timeout": 3, "options": "-c statement_timeout=5000"},
    )
