"""저장소들이 함께 쓰는 열 타입."""

from datetime import UTC

import sqlalchemy as sa


class UtcDateTime(sa.TypeDecorator):
    """SQLite는 시간대를 버리므로 UTC로 바꿔 저장한다. 그래야 시간대가 달라도 순서가 맞다."""

    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else value.astimezone(UTC)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
