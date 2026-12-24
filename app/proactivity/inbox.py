"""받은 소식을 먼저 저장하고, 저장된 것을 하나씩 꺼내 판단한 뒤 사건으로 묶는다.

판단과 묶기는 한 번에 하나씩만 실행한다. 모델을 기다리는 동안 다른 실행이 시작되면, 같은 프로그램
안에서도 같은 소식을 두 번 처리할 수 있다.
"""

import asyncio
import logging
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import sqlalchemy as sa
from langchain_core.language_models import BaseChatModel

from app.contracts import Event, Scope
from app.core.usage import UsageTracker

from .detection import (
    RETRYABLE,
    ModelUnavailable,
    Mute,
    Sleep,
    Unknown,
    UnknownReason,
    read,
    skip_reason,
    track_usage,
    understand,
)
from .grouping import Candidate, Entry, match

logger = logging.getLogger(__name__)

# 모델이 그 소식에만 응답하지 않거나 형식이 틀린 답을 줄 때 판단해 보는 횟수. judge 한 번에 1회씩
# 센다. 장애처럼 어떤 소식을 보내도 실패할 때는 세지 않는다.
MAX_ATTEMPTS = 3
# 원본에는 다른 사람의 개인정보도 들어 있다. 잘못된 판단을 찾아 고칠 동안만 둔다(임시값).
# 요약(what)은 진행 중인 사건에 새 소식을 이어 붙이는 데 필요해 사건이 끝날 때까지 더 둔다.
PAYLOAD_RETENTION = timedelta(days=30)
# 끝나지 않은 사건은 새 소식이 이 기간 동안 없으면 진행 중으로 보지 않는다. 기한이 남았으면 계속 본다.
OPEN_FOR = timedelta(days=30)
# 끝난 사건도 같은 소식이 다른 서비스에서 뒤늦게 올 수 있어 이 기간 동안은 함께 보여 준다.
ENDED_FOR = timedelta(days=3)
# LLM에 한 번에 보여 줄 사건의 수. 넘으면 최근 것만 보여 주고 로그로 알린다(임시값).
MAX_CASES = 100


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
    # 나중에 온 소식이 같은 일인지 알아볼 단서. 원본에서 옮긴 것이라 원본과 함께 지운다.
    sa.Column("clues", sa.Text),
    sa.Column("deadline", _UtcDateTime),
    sa.Column("judged_at", _UtcDateTime),
    # 사건은 따로 저장하지 않는다. 같은 case_id를 가진 소식들이 한 사건이다.
    sa.Column("case_id", sa.Uuid),
    # 확실하지 않아 묶지 않았지만 관련 있을 수 있는 사건.
    sa.Column("maybe_case_id", sa.Uuid),
    sa.Column("case_reason", sa.Text),
    sa.Column("ended", sa.Boolean),
    sa.Column("group_attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Index("ix_proactivity_notices_case", "user_id", "assistant_id", "case_id"),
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
    source: str
    occurred_at: datetime
    outcome: Outcome | None
    reason: str | None
    what: str | None
    deadline: datetime | None


@dataclass(frozen=True)
class Case:
    """한 가지 일에 관한 소식들. 발생한 순서대로 있으므로 마지막 것이 지금 상태다."""

    case_id: UUID
    records: Sequence[Record]
    ended: bool
    # 같은 일일 수 있지만 확실하지 않아 묶지 않은 다른 사건들.
    maybe_same_as: frozenset[UUID]


# 뜻을 파악한 소식만 묶는다. 필요 없는 소식도 넣어야 그 일이 어디까지 진행됐고 끝났는지 알 수 있다.
_GROUPED = (Outcome.NEEDED, Outcome.NOT_NEEDED)


def _record(row) -> Record:
    values = {name: row[name] for name in Record.__dataclass_fields__}
    return Record(**values | {"outcome": row["outcome"] and Outcome(row["outcome"])})


def _event(row) -> Event:
    scope = Scope(**{name: row[name] for name in Scope.model_fields})
    return Event(scope=scope, **{name: row[name] for name in Event.model_fields if name != "scope"})


def _in_progress(now: datetime) -> sa.Select:
    """진행 중인 사건의 ID. 최근에 소식이 왔거나 기한이 남은 사건이다."""
    return (
        sa.select(notices.c.case_id)
        .where(notices.c.case_id.is_not(None))
        .group_by(notices.c.case_id)
        .having(
            sa.or_(
                sa.func.max(notices.c.occurred_at) >= now - OPEN_FOR,
                sa.func.max(notices.c.deadline) >= now,
            )
        )
    )


def _no_mutes(scope: Scope) -> Collection[Mute]:
    return ()


def _same_person(user_id: UUID, assistant_id: UUID) -> sa.ColumnElement[bool]:
    return sa.and_(notices.c.user_id == user_id, notices.c.assistant_id == assistant_id)


def _belongs_to(scope: Scope) -> sa.ColumnElement[bool]:
    return sa.and_(
        _same_person(scope.user_id, scope.assistant_id),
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

    async def judge(
        self,
        model: BaseChatModel,
        mutes_of: Callable[[Scope], Collection[Mute]] = _no_mutes,
        sleep: Sleep = asyncio.sleep,
    ) -> UsageTracker:
        """아직 판단하지 않은 소식을 받은 순서대로 한 번씩 판단하고 모델 사용량을 돌려준다.

        하나가 끝날 때마다 저장하므로 도중에 멈춰도 끝난 것은 다시 판단하지 않는다.
        """
        with self._engine.connect() as conn:
            pending = conn.scalars(
                sa.select(notices.c.event_id)
                .where(notices.c.outcome.is_(None))
                .order_by(notices.c.received_at, notices.c.occurred_at)
            ).all()
        with track_usage() as usage:
            for index, event_id in enumerate(pending):
                # 모델의 답을 기다리는 동안 DB 연결을 붙잡지 않도록 읽기와 저장을 따로 한다.
                if (loaded := self._load(event_id)) is None:
                    continue
                event, attempts = loaded
                try:
                    result = await self._judge_one(event, attempts, model, mutes_of, sleep)
                except ModelUnavailable as error:
                    logger.error(
                        "모델을 부를 수 없어 소식 %d개를 남겨 둠: %s", len(pending) - index, error
                    )
                    break
                with self._engine.begin() as conn:
                    conn.execute(
                        notices.update()
                        .where(notices.c.event_id == event_id, notices.c.outcome.is_(None))
                        .values(**result)
                    )
        return usage

    def _load(self, event_id: UUID) -> tuple[Event, int] | None:
        """앞의 소식을 판단하는 동안 계정 연결을 끊어 지워졌으면 None을 돌려준다."""
        with self._engine.connect() as conn:
            row = (
                conn.execute(sa.select(notices).where(notices.c.event_id == event_id))
                .mappings()
                .one_or_none()
            )
        return row and (_event(row), row["attempts"])

    async def _judge_one(self, event, attempts, model, mutes_of, sleep) -> dict[str, object]:
        """저장할 값을 돌려준다. outcome이 없으면 다음 judge에서 다시 판단한다."""
        done = {"attempts": attempts + 1, "judged_at": self._now()}
        try:
            notice = read(event)
        except Exception as error:
            reason = f"읽지 못함: {type(error).__name__}"
            return done | {"outcome": Outcome.UNKNOWN, "reason": reason}
        if reason := skip_reason(notice, mutes_of(event.scope)):
            return done | {"outcome": Outcome.SKIPPED, "reason": reason}
        result = await understand(notice, model, sleep)
        if isinstance(result, Unknown):
            if result.retryable and attempts + 1 < MAX_ATTEMPTS:
                return {"attempts": attempts + 1}
            return done | {"outcome": Outcome.UNKNOWN, "reason": result.reason.value}
        return done | {
            "outcome": Outcome.NEEDED if result.needed else Outcome.NOT_NEEDED,
            "what": result.what,
            "clues": result.clues,
            "deadline": result.deadline,
        }

    async def group(self, model: BaseChatModel, sleep: Sleep = asyncio.sleep) -> UsageTracker:
        """판단이 끝난 소식을 발생한 순서대로 사건에 넣고 모델 사용량을 돌려준다.

        하나가 끝날 때마다 저장하므로 도중에 멈춰도 이어서 한다. 소식의 판단 결과는 바꾸지 않는다.
        """
        with self._engine.connect() as conn:
            pending = conn.scalars(
                sa.select(notices.c.event_id)
                .where(notices.c.outcome.in_(_GROUPED), notices.c.case_id.is_(None))
                .order_by(notices.c.occurred_at, notices.c.received_at)
            ).all()
        with track_usage() as usage:
            for index, event_id in enumerate(pending):
                with self._engine.connect() as conn:
                    row = (
                        conn.execute(sa.select(notices).where(notices.c.event_id == event_id))
                        .mappings()
                        .one_or_none()
                    )
                    if row is None:
                        continue
                    candidates = self._open_cases(conn, row)
                try:
                    result = await self._group_one(row, candidates, model, sleep)
                except ModelUnavailable as error:
                    logger.error(
                        "모델을 부를 수 없어 묶을 소식 %d개를 남겨 둠: %s",
                        len(pending) - index,
                        error,
                    )
                    break
                with self._engine.begin() as conn:
                    if self._open_cases(conn, row) != candidates:
                        # 기다리는 동안 지운 계정의 내용이 답의 이유에 남아 있을 수 있다.
                        continue
                    conn.execute(
                        notices.update()
                        .where(notices.c.event_id == event_id, notices.c.case_id.is_(None))
                        .values(**result)
                    )
        return usage

    def _open_cases(self, conn: sa.Connection, new) -> list[Candidate]:
        """그 사용자의 진행 중인 사건. 최근에 소식이 온 것부터 돌려준다.

        한 가지 일의 소식이 여러 계정으로 올 수 있어 계정은 나누지 않는다.
        """
        now = self._now()
        person = _same_person(new["user_id"], new["assistant_id"])
        rows = conn.execute(
            sa.select(notices)
            .where(person, notices.c.case_id.in_(_in_progress(now).where(person)))
            .order_by(notices.c.occurred_at, notices.c.received_at)
        ).mappings()
        cases: dict[UUID, list] = {}
        for row in rows:
            cases.setdefault(row["case_id"], []).append(row)
        shown = sorted(
            (
                (case_id, found)
                for case_id, found in cases.items()
                if not found[-1]["ended"]
                or found[-1]["occurred_at"] >= now - ENDED_FOR
                # 기한이 남았는데 끝났다고 했으면 모델이 틀렸을 수 있어 계속 보여 준다.
                or any(row["deadline"] and row["deadline"] >= now for row in found)
            ),
            key=lambda case: case[1][-1]["occurred_at"],
            reverse=True,
        )
        if len(shown) > MAX_CASES:
            logger.warning("진행 중인 사건 %d개 중 최근 %d개만 비교함", len(shown), MAX_CASES)
        target = ("account_id", "source", "resource_id")
        return [
            Candidate(
                case_id,
                [
                    Entry(
                        source=row["source"],
                        occurred_at=row["occurred_at"],
                        what=row["what"],
                        clues=row["clues"],
                        same_resource=all(row[name] == new[name] for name in target),
                    )
                    for row in found
                ],
            )
            for case_id, found in shown[:MAX_CASES]
        ]

    async def _group_one(self, row, candidates, model, sleep) -> dict[str, object]:
        """저장할 값을 돌려준다. case_id가 없으면 다음 group에서 다시 묶는다."""
        attempts = row["group_attempts"] + 1
        answer = await match(
            row["source"], row["occurred_at"], row["what"], row["clues"], candidates, model, sleep
        )
        alone = {"group_attempts": attempts, "case_id": uuid4()}
        if isinstance(answer, UnknownReason):
            if answer in RETRYABLE and attempts < MAX_ATTEMPTS:
                return {"group_attempts": attempts}
            # 잘못 묶으면 소식이 묻히므로 모르면 새 사건으로 둔다.
            return alone | {"case_reason": f"묶지 못함: {answer.value}", "ended": False}
        found = {"case_reason": answer.reason, "ended": answer.ended}
        if answer.verdict == "same":
            return alone | found | {"case_id": candidates[answer.case - 1].case_id}
        if answer.verdict == "maybe":
            return alone | found | {"maybe_case_id": candidates[answer.case - 1].case_id}
        return alone | found

    def cases(self, user_id: UUID, assistant_id: UUID) -> list[Case]:
        """그 사용자의 모든 사건. 최근에 소식이 온 것부터 돌려준다."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                sa.select(notices)
                .where(_same_person(user_id, assistant_id), notices.c.case_id.is_not(None))
                .order_by(notices.c.occurred_at, notices.c.received_at)
            ).mappings()
            found: dict[UUID, list] = {}
            for row in rows:
                found.setdefault(row["case_id"], []).append(row)
        cases = [
            Case(
                case_id=case_id,
                records=[_record(row) for row in members],
                ended=bool(members[-1]["ended"]),
                maybe_same_as=frozenset(
                    row["maybe_case_id"] for row in members if row["maybe_case_id"]
                ),
            )
            for case_id, members in found.items()
        ]
        return sorted(cases, key=lambda case: case.records[-1].occurred_at, reverse=True)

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
            return [_record(row) for row in conn.execute(query).mappings()]

    def purge(self) -> int:
        """판단이 끝나고 보관 기간이 지난 소식의 원본과, 원본에서 옮겨 적은 글을 지운다.

        요약(what)에도 개인정보가 있을 수 있어, 그 사건이 진행 중이 아니게 되면 함께 지운다.
        ID와 발생 시각은 남긴다. 함께 지우면 다시 온 소식을 새 소식으로 착각한다.
        """
        now = self._now()
        over = notices.c.case_id.is_not(None) & notices.c.case_id.not_in(_in_progress(now))
        with self._engine.begin() as conn:
            return conn.execute(
                notices.update()
                .where(
                    notices.c.judged_at <= now - PAYLOAD_RETENTION,
                    sa.or_(
                        notices.c.payload.is_not(None),
                        notices.c.clues.is_not(None),
                        notices.c.case_reason.is_not(None),
                        notices.c.what.is_not(None) & over,
                    ),
                )
                .values(
                    payload=sa.null(),
                    clues=None,
                    case_reason=None,
                    what=sa.case((over, None), else_=notices.c.what),
                )
            ).rowcount

    def forget(self, scope: Scope) -> int:
        """연결을 끊은 계정의 원본, 결과, 기록을 모두 지운다."""
        with self._engine.begin() as conn:
            deleted = conn.execute(notices.delete().where(_belongs_to(scope))).rowcount
            # 다른 계정의 소식을 묶은 이유에도 지운 소식의 내용이 적혀 있을 수 있다.
            conn.execute(
                notices.update()
                .where(_same_person(scope.user_id, scope.assistant_id))
                .values(case_reason=None)
            )
            return deleted
