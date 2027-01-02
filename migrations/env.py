"""관리자용 마이그레이션. API 런타임에는 이 연결 정보를 전달하지 않는다."""

import os

from alembic import context
from sqlalchemy import create_engine, pool

from app.core.developer_keys import keys
from app.integration.connections import metadata as connections
from app.proactivity.store import metadata as proactivity

# 여기에 없는 표는 alembic check가 확인하지 않는다.
tables = [keys.metadata, proactivity, connections]

if context.is_offline_mode():
    context.configure(dialect_name="postgresql", literal_binds=True, target_metadata=tables)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(os.environ["MIGRATION_DATABASE_URL"], poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=tables)
        with context.begin_transaction():
            context.run_migrations()
