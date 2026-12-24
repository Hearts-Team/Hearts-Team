"""받은 소식을 먼저 저장하고, 저장된 것을 하나씩 꺼내 판단한다.

판단은 프로그램 하나가 맡는다고 본다. 여럿이 함께 꺼내면 같은 소식을 두 번 판단할 수 있다.
"""

import logging
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

import sqlalchemy as sa
from langchain_core.language_models import BaseChatModel

from app.contracts import Event, Scope

from .detection import ModelUnavailable, Mute, Unknown, read, skip_reason, understand

logger = logging.getLogger(__name__)

# 모델이 응답하지 않거나 형식이 틀린 답을 준 소식을 판단해 보는 횟수. judge 한 번에 1회씩 센다.
MAX_ATTEMPTS = 3
# 원본에는 다른 사람의 개인정보도 들어 있다. 잘못된 판단을 찾아 고칠 동안만 둔다(임시값).
PAYLOAD_RETENTION = timedelta(days=30)


class _UtcDateTime(sa.TypeDecorator):
    """SQLite는 시간대를 버리므로 UTC로 바꿔 저장한다. 그래야 시간대가 달라도 순서가 맞다."""

    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else value.astimezone(UTC)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


metadata = sa.MetaData()
notices = sa.Table(
    "proactivity_notices",
    metadata,
    sa.Column("event_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    sa.Column("account_id", sa.Uuid),
    sa.Column("source", sa.Text, nullable=False),
    sa.Column("event_type", sa.Text, nullable=False),
    sa.Column("resource_id", sa.Text, nullable=False),
    sa.Column("revision", sa.Text, nullable=False),
    sa.Column("occurred_at", _UtcDateTime, nullable=False),
    sa.Column("received_at", _UtcDateTime, nullable=False),
    # 보관 기간이 지나면 비운다.
    sa.Column("payload", sa.JSON(none_as_null=True)),
    sa.Column("attempts", sa.Integer, nullable=False),
    # 비어 있으면 아직 판단하지 않은 소식이다. 결과와 함께 한 번에 채운다.
    sa.Column("outcome", sa.String(16)),
    sa.Column("reason", sa.Text),
    sa.Column("what", sa.Text),
    sa.Column("deadline", _UtcDateTime),
    sa.Column("judged_at", _UtcDateTime),
    sa.Index(
        "ix_proactivity_notices_resource",
        "user_id",
        "account_id",
        "source",
        "resource_id",
        "occurred_at",
    ),
)


class Outcome(StrEnum):
    NEEDED = "needed"
    NOT_NEEDED = "not_needed"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Record:
    """저장된 소식의 판단 결과. outcome이 없으면 아직 판단하지 않았다."""

    event_id: UUID
    occurred_at: datetime
    outcome: Outcome | None
    reason: str | None
    what: str | None
    deadline: datetime | None


def _no_mutes(scope: Scope) -> Collection[Mute]:
    return ()


def _belongs_to(scope: Scope) -> sa.ColumnElement[bool]:
    return sa.and_(
        notices.c.user_id == scope.user_id,
        notices.c.assistant_id == scope.assistant_id,
        notices.c.account_id == scope.account_id,
    )


class Inbox:
    def __init__(self, engine: sa.Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._engine = engine
        self._now = now

    def receive(self, events: Iterable[Event]) -> int:
        """처음 받은 소식만 저장하고 그 수를 돌려준다.

        오류 없이 끝나면 모두 저장된 것이다. 오류가 나면 하나도 저장되지 않으므로 다시 보내면 된다.
        """
        incoming = {event.event_id: event for event in events}
        with self._engine.begin() as conn:
            known = set(
                conn.scalars(
                    sa.select(notices.c.event_id).where(notices.c.event_id.in_(list(incoming)))
                )
            )
            rows = [
                {
                    **event.model_dump(exclude={"scope"}),
                    **event.scope.model_dump(),
                    "received_at": self._now(),
                    "attempts": 0,
                }
                for event_id, event in incoming.items()
                if event_id not in known
            ]
            if rows:
                conn.execute(notices.insert(), rows)
        return len(rows)

    def judge(
        self,
        model: BaseChatModel,
        mutes_of: Callable[[Scope], Collection[Mute]] = _no_mutes,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """아직 판단하지 않은 소식을 받은 순서대로 한 번씩 판단한다.

        하나가 끝날 때마다 저장하므로 도중에 멈춰도 끝난 것은 다시 판단하지 않는다.
        """
        with self._engine.connect() as conn:
            pending = conn.scalars(
                sa.select(notices.c.event_id)
                .where(notices.c.outcome.is_(None))
                .order_by(notices.c.received_at, notices.c.occurred_at)
            ).all()
        for index, event_id in enumerate(pending):
            # 모델의 답을 기다리는 동안 DB 연결을 붙잡지 않도록 읽기와 저장을 따로 한다.
            event, attempts = self._load(event_id)
            try:
                result = self._judge_one(event, attempts, model, mutes_of, sleep)
            except ModelUnavailable as error:
                logger.error(
                    "모델을 부를 수 없어 소식 %d개를 남겨 둠: %s", len(pending) - index, error
                )
                return
            with self._engine.begin() as conn:
                conn.execute(
                    notices.update()
                    .where(notices.c.event_id == event_id, notices.c.outcome.is_(None))
                    .values(**result)
                )

    def _load(self, event_id: UUID) -> tuple[Event, int]:
        with self._engine.connect() as conn:
            row = (
                conn.execute(sa.select(notices).where(notices.c.event_id == event_id))
                .mappings()
                .one()
            )
        scope = Scope(**{name: row[name] for name in Scope.model_fields})
        fields = {name: row[name] for name in Event.model_fields if name != "scope"}
        return Event(scope=scope, **fields), row["attempts"]

    def _judge_one(self, event, attempts, model, mutes_of, sleep) -> dict[str, object]:
        """저장할 값을 돌려준다. outcome이 없으면 다음 judge에서 다시 판단한다."""
        done = {"attempts": attempts + 1, "judged_at": self._now()}
        try:
            notice = read(event)
        except Exception as error:
            reason = f"읽지 못함: {type(error).__name__}"
            return done | {"outcome": Outcome.UNKNOWN, "reason": reason}
        if reason := skip_reason(notice, mutes_of(event.scope)):
            return done | {"outcome": Outcome.SKIPPED, "reason": reason}
        result = understand(notice, model, sleep)
        if isinstance(result, Unknown):
            if result.retryable and attempts + 1 < MAX_ATTEMPTS:
                return {"attempts": attempts + 1}
            return done | {"outcome": Outcome.UNKNOWN, "reason": result.reason.value}
        return done | {
            "outcome": Outcome.NEEDED if result.needed else Outcome.NOT_NEEDED,
            "what": result.what,
            "deadline": result.deadline,
        }

    def latest(self, scope: Scope, source: str, resource_id: str) -> list[Record]:
        """한 대상에서 가장 나중에 일어난 소식. 도착한 순서와는 관계없다.

        발생 시각이 같은 소식이 여럿이면 어느 것이 최신인지 알 수 없으므로 모두 돌려준다.
        """
        same = sa.and_(
            _belongs_to(scope), notices.c.source == source, notices.c.resource_id == resource_id
        )
        newest = sa.select(sa.func.max(notices.c.occurred_at)).where(same).scalar_subquery()
        query = sa.select(*(notices.c[name] for name in Record.__dataclass_fields__)).where(
            same, notices.c.occurred_at == newest
        )
        with self._engine.connect() as conn:
            return [
                Record(**row | {"outcome": row["outcome"] and Outcome(row["outcome"])})
                for row in map(dict, conn.execute(query).mappings())
            ]

    def purge(self) -> int:
        """판단이 끝나고 보관 기간이 지난 소식의 원본을 지운다.

        ID와 발생 시각은 남긴다. 함께 지우면 다시 온 소식을 새 소식으로 착각한다.
        """
        with self._engine.begin() as conn:
            return conn.execute(
                notices.update()
                .where(
                    notices.c.judged_at <= self._now() - PAYLOAD_RETENTION,
                    notices.c.payload.is_not(None),
                )
                .values(payload=sa.null())
            ).rowcount

    def forget(self, scope: Scope) -> int:
        """연결을 끊은 계정의 원본, 결과, 기록을 모두 지운다."""
        with self._engine.begin() as conn:
            return conn.execute(notices.delete().where(_belongs_to(scope))).rowcount
