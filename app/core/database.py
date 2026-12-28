"""개발자 키와 일정 제안의 PostgreSQL 연결. API에는 제한된 계정의 접속 정보만 전달한다."""

import os

from sqlalchemy import Engine, create_engine, make_url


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


def booking_database() -> Engine:
    # 실행 DB의 제한된 계정만 재사용한다. 관리자 DSN이나 별도 DB 경로는 받지 않는다.
    source = os.getenv("RUNTIME_DATABASE_URL", "").strip()
    if not source.startswith("postgresql://"):
        raise RuntimeError("예약에는 Runtime PostgreSQL 연결이 필요합니다.")
    url = make_url(source).set(drivername="postgresql+psycopg")
    return create_engine(
        url,
        hide_parameters=True,
        pool_pre_ping=True,
        pool_size=3,
        max_overflow=2,
        pool_timeout=5,
        connect_args={
            "options": "-c search_path=public -c statement_timeout=5000",
            "connect_timeout": 3,
        },
    )
