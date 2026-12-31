"""받은 소식을 먼저 저장하고, 저장된 것을 하나씩 꺼내 판단한 뒤 사건으로 묶는다.

한 스케줄러에서는 각 단계의 중복 시작을 막는다. 서버 간 실행권과 복구는 이 잠금으로 보장하지 않는다.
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
from app.core.structured_gateway import observe_submission
from app.core.usage import UsageTracker

from .columns import UtcDateTime
from .detection import (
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

# 원본에는 다른 사람의 개인정보도 들어 있다. 잘못된 판단을 찾아 고칠 동안만 둔다(임시값).
# 요약(what)은 진행 중인 사건에 새 소식을 이어 붙이는 데 필요해 사건이 끝날 때까지 더 둔다.
PAYLOAD_RETENTION = timedelta(days=30)
# 끝나지 않은 사건은 새 소식이 이 기간 동안 없으면 진행 중으로 보지 않는다. 기한이 남았으면 계속 본다.
OPEN_FOR = timedelta(days=30)
# 끝난 사건도 같은 소식이 다른 서비스에서 뒤늦게 올 수 있어 이 기간 동안은 함께 보여 준다.
ENDED_FOR = timedelta(days=3)
# LLM에 한 번에 보여 줄 사건의 수. 넘으면 최근 것만 보여 주고 로그로 알린다(임시값).
MAX_CASES = 100
# 언제까지 와야 하는지 적혀 있지 않은 답장이나 물건을 기다리는 기간(임시값).
DEFAULT_WAIT = timedelta(days=3)
# 기한이나 와야 할 시각이 지나도 이 기간 동안은 해결을 기다린다. 늦게 온 물건이나 답장을 그 일에
# 이어 붙이고, 더 오래된 일은 새로 꺼내지 않는다(임시값).
STALE_AFTER = timedelta(days=7)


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
    sa.Column("occurred_at", UtcDateTime, nullable=False),
    sa.Column("received_at", UtcDateTime, nullable=False),
    # 보관 기간이 지나면 비운다.
    sa.Column("payload", sa.JSON(none_as_null=True)),
    sa.Column("attempts", sa.Integer, nullable=False),
    # 비어 있으면 아직 판단하지 않은 소식이다. 결과와 함께 한 번에 채운다.
    sa.Column("outcome", sa.String(16)),
    sa.Column("reason", sa.Text),
    sa.Column("what", sa.Text),
    # 나중에 온 소식이 같은 일인지 알아볼 단서. 원본에서 옮긴 것이라 원본과 함께 지운다.
    sa.Column("clues", sa.Text),
    sa.Column("deadline", UtcDateTime),
    # 사용자가 직접 가거나 참여하는 일정.
    sa.Column("starts", UtcDateTime),
    sa.Column("ends", UtcDateTime),
    sa.Column("place", sa.Text),
    # 앞서 정해진 것이 바뀌었다고 말하는 소식인가.
    sa.Column("changed", sa.Boolean),
    sa.Column("cancelled", sa.Boolean),
    # 앞으로 와야 하는 것과, 오지 않으면 문제가 되는 시각.
    sa.Column("awaiting", sa.Text),
    sa.Column("wait_until", UtcDateTime),
    # 언제 오는지 적혀 있지 않아 DEFAULT_WAIT로 정했는가.
    sa.Column("wait_guessed", sa.Boolean),
    sa.Column("judged_at", UtcDateTime),
    # 사건은 따로 저장하지 않는다. 같은 case_id를 가진 소식들이 한 사건이다.
    sa.Column("case_id", sa.Uuid),
    # 확실하지 않아 묶지 않았지만 관련 있을 수 있는 사건.
    sa.Column("maybe_case_id", sa.Uuid),
    sa.Column("case_reason", sa.Text),
    sa.Column("ended", sa.Boolean),
    # 그 사건에서 기다리던 것이 이 소식으로 왔는가.
    sa.Column("arrived", sa.Boolean),
    # 기한까지 해야 했던 일을 마쳤다고 말하는가.
    sa.Column("done", sa.Boolean),
    # 늦게 처리한 소식의 기한이나 기다리는 것이, 뒤에 일어난 소식으로 이미 해결됐는가.
    sa.Column("settled", sa.Boolean),
    # 사건에 몇 번째로 넣었는가. 발생한 순서와 다를 수 있다.
    sa.Column("case_order", sa.Integer),
    # 그 사건의 앞 소식과 맞지 않는 내용.
    sa.Column("mismatch", sa.Text),
    sa.Column("group_attempts", sa.Integer, nullable=False, server_default="0"),
    sa.Index("ix_proactivity_notices_case", "user_id", "assistant_id", "case_id"),
    sa.Index("ix_proactivity_notices_deadline", "deadline"),
    sa.Index("ix_proactivity_notices_wait_until", "wait_until"),
    sa.Index(
        "ix_proactivity_notices_resource",
        "user_id",
        "account_id",
        "source",
        "resource_id",
        "occurred_at",
    ),
)
# 소식 하나만 보아서는 알 수 없는 문제. 찾는 방법은 watch.py에 있다.
signals = sa.Table(
    "proactivity_signals",
    metadata,
    # 종류, 사건, 값으로 만든다. 같은 문제를 두 번 남기지 않는다.
    sa.Column("key", sa.String(120), primary_key=True),
    # 사건에 든 소식이 하나라도 지워지면 이유에 그 내용이 남지 않게 함께 지운다.
    sa.Column("case_id", sa.Uuid, nullable=False),
    sa.Column("other_case_id", sa.Uuid),
    # 판단할 때 본 값. 달라지면 문제가 아니라고 했던 것을 다시 확인한다.
    sa.Column("basis", sa.String(64)),
    # 비어 있으면 LLM의 답을 아직 받지 못한 것이다.
    sa.Column("verdict", sa.String(16)),
    sa.Column("reason", sa.Text),
    sa.Column("attempts", sa.Integer, nullable=False),
    sa.Column("found_at", UtcDateTime, nullable=False),
)
# 연결된 계정과 서비스마다 어디까지 읽었는가.
cursors = sa.Table(
    "proactivity_cursors",
    metadata,
    # 계정 ID가 없을 수 있어 범위와 서비스를 이어 붙인 글을 키로 쓴다.
    sa.Column("key", sa.Text, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    sa.Column("account_id", sa.Uuid),
    # 뜻은 그 서비스의 수집기만 안다. 크기를 비교하지 않는다.
    sa.Column("cursor", sa.Text, nullable=False),
    # 이 시각까지 온 소식은 모두 가져왔다.
    sa.Column("collected_until", UtcDateTime, nullable=False),
    # 이력이 지워져 가져오지 못한 소식이 있을 수 있는 때.
    sa.Column("lost_at", UtcDateTime),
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
    starts: datetime | None
    ends: datetime | None
    place: str | None
    changed: bool | None
    cancelled: bool | None
    awaiting: str | None
    wait_until: datetime | None
    wait_guessed: bool | None
    arrived: bool | None
    done: bool | None
    settled: bool | None
    ended: bool | None
    mismatch: str | None


@dataclass(frozen=True)
class Case:
    """한 가지 일에 관한 소식들. 발생한 순서대로 있으므로 마지막 것이 지금 상태다."""

    case_id: UUID
    records: Sequence[Record]
    ended: bool
    # 같은 일일 수 있지만 확실하지 않아 묶지 않은 다른 사건들.
    maybe_same_as: frozenset[UUID]


# 뜻을 파악한 소식만 묶는다. 필요 없는 소식도 넣어야 그 일이 어디까지 진행됐고 끝났는지 알 수 있다.
GROUPED = (Outcome.NEEDED, Outcome.NOT_NEEDED)
# 모델의 설명(case_reason)은 보관 기한이 짧다. 이 표시는 서버가 정한 상태만 담는다.
GROUP_UNCONFIRMED = "사건 연결 미확인"


def _record(row) -> Record:
    values = {name: row[name] for name in Record.__dataclass_fields__}
    return Record(**values | {"outcome": row["outcome"] and Outcome(row["outcome"])})


def _event(row) -> Event:
    scope = Scope(**{name: row[name] for name in Scope.model_fields})
    return Event(scope=scope, **{name: row[name] for name in Event.model_fields if name != "scope"})


# 이 가운데 하나라도 앞으로 남아 있으면 그 일은 아직 끝나지 않았다고 본다.
_AHEAD = ("deadline", "starts", "ends", "wait_until")


def _in_progress(now: datetime) -> sa.Select:
    """진행 중인 사건의 ID. 최근에 소식이 왔거나, 기한이나 일정이나 기다리는 것이 남은 사건이다.

    남은 시각이 막 지난 사건도 넣는다. 늦게 온 물건이 바로 그때 도착한다.
    """
    return (
        sa.select(notices.c.case_id)
        .where(notices.c.case_id.is_not(None))
        .group_by(notices.c.case_id)
        .having(
            sa.or_(
                sa.func.max(notices.c.occurred_at) >= now - OPEN_FOR,
                *(sa.func.max(notices.c[name]) >= now - STALE_AFTER for name in _AHEAD),
            )
        )
    )


def _ended(rows) -> bool:
    """발생한 순서로 늘어놓은 소식들에서 그 일이 끝났는가.

    소식을 추가할 때 사건 전체의 종료 여부를 판단한다. "납부 완료"가 독촉 문자보다 늦게
    처리돼도 끝난 것을 알 수 있다.
    """
    return bool(rows[-1]["ended"] or max(rows, key=lambda row: row["case_order"])["ended"])


_ENTRY_FIELDS = (
    "source",
    "occurred_at",
    "what",
    "clues",
    "starts",
    "place",
    "deadline",
    "awaiting",
    "wait_until",
)
_RESOURCE = ("account_id", "source", "resource_id")


def _notice_columns(*names: str):
    return tuple(notices.c[name] for name in dict.fromkeys(names))


_GROUP_COLUMNS = _notice_columns(
    *_ENTRY_FIELDS, *_RESOURCE, "user_id", "assistant_id", "group_attempts", "cancelled", "changed"
)
_OPEN_COLUMNS = _notice_columns(
    *_ENTRY_FIELDS, *_RESOURCE, *_AHEAD, "case_id", "case_order", "ended"
)
_CASE_COLUMNS = _notice_columns(
    *Record.__dataclass_fields__, "case_id", "case_order", "maybe_case_id"
)


def _entry(row, same_resource: bool = False) -> Entry:
    return Entry(**{name: row[name] for name in _ENTRY_FIELDS}, same_resource=same_resource)


def _no_mutes(scope: Scope) -> Collection[Mute]:
    return ()


def _same_person(user_id: UUID, assistant_id: UUID) -> sa.ColumnElement[bool]:
    return sa.and_(notices.c.user_id == user_id, notices.c.assistant_id == assistant_id)


def _belongs_to(scope: Scope) -> sa.ColumnElement[bool]:
    return sa.and_(
        _same_person(scope.user_id, scope.assistant_id),
        notices.c.account_id == scope.account_id,
    )


def _cursor_key(scope: Scope, source: str) -> str:
    return f"{scope.user_id}/{scope.assistant_id}/{scope.account_id}/{source}"


def _apart(reason: UnknownReason, attempts: int) -> dict[str, object]:
    # 잘못 묶으면 소식이 묻히므로 모르면 새 사건으로 둔다.
    return {
        "case_id": uuid4(),
        "group_attempts": attempts,
        "reason": GROUP_UNCONFIRMED,
        "case_reason": f"묶지 못함: {reason.value}",
        "ended": False,
    }


class Inbox:
    def __init__(self, engine: sa.Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._engine = engine
        self._now = now
        self._judging = asyncio.Lock()
        self._grouping = asyncio.Lock()
        # 전송 후 쓰기 실패 시 다음 주기는 미확인 처리만 한다. 원문이나 답은 보관하지 않는다.
        self._unsaved_judgments: set[UUID] = set()
        self._unsaved_groups: set[UUID] = set()

    def receive(self, events: Iterable[Event]) -> int:
        """처음 받은 소식만 저장하고 그 수를 돌려준다.

        오류 없이 끝나면 모두 저장된 것이다. 오류가 나면 하나도 저장되지 않으므로 다시 보내면 된다.
        """
        with self._engine.begin() as conn:
            return self._add(conn, events)

    def _add(self, conn: sa.Connection, events: Iterable[Event]) -> int:
        incoming = {event.event_id: event for event in events}
        if not incoming:
            return 0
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

    def cursor(self, scope: Scope, source: str) -> str | None:
        """그 계정의 서비스를 어디까지 읽었는지. 읽은 적이 없으면 None을 돌려준다."""
        query = sa.select(cursors.c.cursor).where(cursors.c.key == _cursor_key(scope, source))
        with self._engine.connect() as conn:
            return conn.scalar(query)

    def advance(
        self,
        scope: Scope,
        source: str,
        events: Iterable[Event],
        before: str | None,
        after: str,
        until: datetime,
        lost: bool = False,
    ) -> int | None:
        """before부터 읽은 소식과 다음에 읽을 위치를 함께 저장하고 처음 받은 소식의 수를 돌려준다.

        둘 중 하나만 저장되는 일은 없다. 읽는 동안 계정 연결을 끊었거나 다른 실행이 먼저 읽었으면
        아무것도 저장하지 않고 None을 돌려준다.
        """
        key = _cursor_key(scope, source)
        values = {"cursor": after, "collected_until": until} | ({"lost_at": until} if lost else {})
        with self._engine.begin() as conn:
            if before is None:
                conn.execute(cursors.insert().values(key=key, **scope.model_dump(), **values))
            elif not conn.execute(
                cursors.update()
                .where(cursors.c.key == key, cursors.c.cursor == before)
                .values(**values)
            ).rowcount:
                return None
            return self._add(conn, events)

    def collected_until(self, scope: Scope, source: str) -> datetime | None:
        """그 계정의 서비스에서 언제까지 온 소식을 빠짐없이 가져왔는지. 모르면 None을 돌려준다.

        이력이 지워져 놓친 소식에 답장이 있었을 수 있다. 오래된 일을 새로 꺼내지 않게 될 때까지는
        모른다고 한다.
        """
        query = sa.select(cursors).where(cursors.c.key == _cursor_key(scope, source))
        with self._engine.connect() as conn:
            row = conn.execute(query).mappings().one_or_none()
        if row is None or (row["lost_at"] and row["lost_at"] > self._now() - STALE_AFTER):
            return None
        return row["collected_until"]

    async def judge(
        self,
        model: BaseChatModel | None,
        mutes_of: Callable[[Scope], Collection[Mute]] = _no_mutes,
        sleep: Sleep = asyncio.sleep,
    ) -> UsageTracker:
        """아직 판단하지 않은 소식을 받은 순서대로 한 번씩 판단하고 모델 사용량을 돌려준다.

        하나가 끝날 때마다 저장하므로 도중에 멈춰도 끝난 것은 다시 판단하지 않는다.
        """
        async with self._judging:
            return await self._judge_pending(model, mutes_of, sleep)

    async def _judge_pending(self, model, mutes_of, sleep) -> UsageTracker:
        with self._engine.connect() as conn:
            pending = conn.scalars(
                sa.select(notices.c.event_id)
                # 구버전 시도 이력은 미처리 상태 그대로 둔다. 새 판단이나 확정으로 바꾸지 않는다.
                .where(notices.c.outcome.is_(None), notices.c.attempts == 0)
                .order_by(notices.c.received_at, notices.c.occurred_at)
            ).all()
        self._unsaved_judgments.intersection_update(pending)
        with track_usage() as usage:
            for index, event_id in enumerate(pending):
                # 모델의 답을 기다리는 동안 DB 연결을 붙잡지 않도록 읽기와 저장을 따로 한다.
                if (event := self._load(event_id)) is None:
                    continue
                cancelled = None
                try:
                    with observe_submission() as submitted:
                        result = await self._judge_one(event, model, mutes_of, sleep)
                    stop = submitted.rejected
                except asyncio.CancelledError as error:
                    if not submitted.attempted:
                        raise
                    cancelled = error
                    result = {
                        "attempts": 1,
                        "outcome": Outcome.UNKNOWN,
                        "reason": UnknownReason.NO_RESPONSE.value,
                        "judged_at": self._now(),
                    }
                    stop = True
                except ModelUnavailable as error:
                    logger.error(
                        "모델을 부를 수 없어 소식 %d개를 남겨 둠: %s",
                        len(pending) - index - int(not error.unsent),
                        error,
                    )
                    if error.unsent:
                        break
                    result = {
                        "attempts": 1,
                        "judged_at": self._now(),
                        "outcome": Outcome.UNKNOWN,
                        "reason": UnknownReason.UNAVAILABLE.value,
                    }
                    stop = True
                if submitted.attempted:
                    self._unsaved_judgments.add(event_id)
                with self._engine.begin() as conn:
                    conn.execute(
                        notices.update()
                        .where(
                            notices.c.event_id == event_id,
                            notices.c.outcome.is_(None),
                            notices.c.attempts == 0,
                        )
                        .values(**result)
                    )
                self._unsaved_judgments.discard(event_id)
                if cancelled is not None:
                    raise cancelled
                if stop:
                    break
        return usage

    def _load(self, event_id: UUID) -> Event | None:
        """앞의 소식을 판단하는 동안 계정 연결을 끊어 지워졌으면 None을 돌려준다."""
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    sa.select(notices).where(
                        notices.c.event_id == event_id,
                        notices.c.outcome.is_(None),
                        notices.c.attempts == 0,
                    )
                )
                .mappings()
                .one_or_none()
            )
        return _event(row) if row is not None else None

    async def _judge_one(self, event, model, mutes_of, sleep) -> dict[str, object]:
        if event.event_id in self._unsaved_judgments:
            return {
                "attempts": 1,
                "judged_at": self._now(),
                "outcome": Outcome.UNKNOWN,
                "reason": UnknownReason.NO_RESPONSE.value,
            }
        done = {"attempts": 1, "judged_at": self._now()}
        try:
            notice = read(event)
        except Exception as error:
            reason = f"읽지 못함: {type(error).__name__}"
            return done | {"outcome": Outcome.UNKNOWN, "reason": reason}
        if reason := skip_reason(notice, mutes_of(event.scope)):
            return done | {"outcome": Outcome.SKIPPED, "reason": reason}
        result = await understand(notice, model, sleep)
        if isinstance(result, Unknown):
            return done | {"outcome": Outcome.UNKNOWN, "reason": result.reason.value}
        wait_until = result.awaiting and (result.awaited_by or event.occurred_at + DEFAULT_WAIT)
        return done | {
            "outcome": Outcome.NEEDED if result.needed else Outcome.NOT_NEEDED,
            "wait_until": wait_until,
            "wait_guessed": bool(result.awaiting and not result.awaited_by),
            **result.model_dump(
                include={
                    *("what", "clues", "deadline", "starts", "ends", "place", "changed"),
                    *("cancelled", "awaiting"),
                }
            ),
        }

    async def group(
        self, model: BaseChatModel | None, sleep: Sleep = asyncio.sleep
    ) -> UsageTracker:
        """판단이 끝난 소식을 발생한 순서대로 사건에 넣고 모델 사용량을 돌려준다.

        하나가 끝날 때마다 저장하므로 도중에 멈춰도 이어서 한다. 소식의 판단 결과는 바꾸지 않는다.
        """
        async with self._grouping:
            return await self._group_pending(model, sleep)

    async def _group_pending(self, model, sleep) -> UsageTracker:
        with self._engine.connect() as conn:
            pending = conn.scalars(
                sa.select(notices.c.event_id)
                .where(
                    notices.c.outcome.in_(GROUPED),
                    notices.c.case_id.is_(None),
                    notices.c.group_attempts == 0,
                )
                .order_by(notices.c.occurred_at, notices.c.received_at)
            ).all()
        self._unsaved_groups.intersection_update(pending)
        with track_usage() as usage:
            for index, event_id in enumerate(pending):
                with self._engine.connect() as conn:
                    query = sa.select(*_GROUP_COLUMNS).where(
                        notices.c.event_id == event_id,
                        notices.c.case_id.is_(None),
                        notices.c.group_attempts == 0,
                    )
                    row = conn.execute(query).mappings().one_or_none()
                    if row is None:
                        continue
                    candidates = self._open_cases(conn, row)
                cancelled = None
                try:
                    with observe_submission() as submitted:
                        if event_id in self._unsaved_groups:
                            result = _apart(UnknownReason.NO_RESPONSE, 1)
                        else:
                            result = await self._group_one(row, candidates, model, sleep)
                    stop = submitted.rejected
                except asyncio.CancelledError as error:
                    if not submitted.attempted:
                        raise
                    cancelled = error
                    result = _apart(UnknownReason.NO_RESPONSE, 1)
                    stop = True
                except ModelUnavailable as error:
                    logger.error(
                        "모델을 부를 수 없어 묶을 소식 %d개를 남겨 둠: %s",
                        len(pending) - index - int(not error.unsent),
                        error,
                    )
                    if error.unsent:
                        break
                    result = _apart(UnknownReason.UNAVAILABLE, 1)
                    stop = True
                if submitted.attempted:
                    self._unsaved_groups.add(event_id)
                with self._engine.begin() as conn:
                    if not stop and self._open_cases(conn, row) != candidates:
                        # 기다리는 동안 지운 계정의 내용이 답의 이유에 남아 있을 수 있다.
                        self._unsaved_groups.discard(event_id)
                        continue
                    if case_id := result.get("case_id"):
                        last = sa.select(sa.func.max(notices.c.case_order))
                        last = conn.scalar(last.where(notices.c.case_id == case_id))
                        result["case_order"] = (last or 0) + 1
                    conn.execute(
                        notices.update()
                        .where(
                            notices.c.event_id == event_id,
                            notices.c.case_id.is_(None),
                            notices.c.group_attempts == 0,
                        )
                        .values(**result)
                    )
                self._unsaved_groups.discard(event_id)
                if cancelled is not None:
                    raise cancelled
                if stop:
                    break
        return usage

    def _open_cases(self, conn: sa.Connection, new) -> list[Candidate]:
        """그 사용자의 진행 중인 사건. 최근에 소식이 온 것부터 돌려준다.

        한 가지 일의 소식이 여러 계정으로 올 수 있어 계정은 나누지 않는다.
        """
        now = self._now()
        person = _same_person(new["user_id"], new["assistant_id"])
        rows = conn.execute(
            sa.select(*_OPEN_COLUMNS)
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
                if not _ended(found)
                or found[-1]["occurred_at"] >= now - ENDED_FOR
                # 남은 것이 있는데 끝났다고 했으면 모델이 틀렸을 수 있어 계속 보여 준다.
                or any(row[name] and row[name] >= now for row in found for name in _AHEAD)
            ),
            key=lambda case: case[1][-1]["occurred_at"],
            reverse=True,
        )
        if len(shown) > MAX_CASES:
            logger.warning("진행 중인 사건 %d개 중 최근 %d개만 비교함", len(shown), MAX_CASES)
        return [
            Candidate(
                case_id,
                [_entry(row, all(row[name] == new[name] for name in _RESOURCE)) for row in found],
            )
            for case_id, found in shown[:MAX_CASES]
        ]

    async def _group_one(self, row, candidates, model, sleep) -> dict[str, object]:
        alone = {"group_attempts": 1, "case_id": uuid4()}
        upcoming = row["starts"] and row["starts"] > row["occurred_at"] and not row["cancelled"]
        # 후보가 없으면 새 사건이며, 아래의 종료 조건도 이미 거짓으로 정해져 있다.
        if not candidates and (upcoming or row["awaiting"]):
            return alone | {"case_reason": "비교할 사건이 없고 남은 일이 있음", "ended": False}
        answer = await match(_entry(row), candidates, model, sleep)
        if isinstance(answer, UnknownReason):
            return _apart(answer, 1)
        same = answer.verdict == "same" and candidates[answer.case - 1]
        # 사건에 더 나중에 일어난 소식이 있으면, 이 소식이 바라던 일은 이미 해결됐을 수 있다.
        late = same and same.entries[-1].occurred_at > row["occurred_at"]
        # 바라는 것이 없는 소식이면, 늦게 처리한 도착이나 완료 소식일 뿐이다.
        hopes = row["awaiting"] or row["deadline"]
        settled = bool(late and hopes and (answer.arrived or answer.done or answer.ended))
        # 앞으로 있을 일정이나 기다릴 것을 알리는 소식으로 그 일이 끝날 수는 없다.
        ended = answer.ended and not upcoming and (settled or not row["awaiting"])
        found = {"case_reason": answer.reason, "ended": ended}
        if same:
            found |= {
                "case_id": same.case_id,
                "arrived": answer.arrived and not settled,
                "done": answer.done and not settled,
                "settled": settled,
                "mismatch": answer.mismatch,
                # 서로 다른 내용이 남아 있으면 확인할 일이 있으므로 끝난 것이 아니다.
                "ended": ended and not answer.mismatch,
            }
            if row["changed"] and row["starts"] is None and answer.starts:
                found |= {"starts": answer.starts, "ended": False}
            return alone | found
        if answer.verdict == "maybe":
            return alone | found | {"maybe_case_id": candidates[answer.case - 1].case_id}
        return alone | found

    def cases(self, user_id: UUID, assistant_id: UUID) -> list[Case]:
        """그 사용자의 모든 사건. 최근에 소식이 온 것부터 돌려준다."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                sa.select(*_CASE_COLUMNS)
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
                ended=_ended(members),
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
        # 진행 중인 사건에 새 소식을 이어 붙이고 문제를 찾는 데 쓰는 글.
        kept = [notices.c[name] for name in ("what", "place", "awaiting", "mismatch")]
        with self._engine.begin() as conn:
            conn.execute(
                signals.update()
                .where(signals.c.found_at <= now - PAYLOAD_RETENTION)
                .values(reason=None)
            )
            return conn.execute(
                notices.update()
                .where(
                    notices.c.judged_at <= now - PAYLOAD_RETENTION,
                    sa.or_(
                        notices.c.payload.is_not(None),
                        notices.c.clues.is_not(None),
                        notices.c.case_reason.is_not(None),
                        sa.or_(*(column.is_not(None) for column in kept)) & over,
                    ),
                )
                .values(
                    payload=sa.null(),
                    clues=None,
                    case_reason=None,
                    **{column.name: sa.case((over, None), else_=column) for column in kept},
                )
            ).rowcount

    def forget(self, scope: Scope) -> int:
        """연결을 끊은 계정의 원본, 결과, 기록과 읽던 위치를 모두 지운다."""
        account = (cursors.c[name] == value for name, value in scope.model_dump().items())
        with self._engine.begin() as conn:
            conn.execute(cursors.delete().where(*account))
            touched = list(
                conn.scalars(
                    sa.select(notices.c.case_id)
                    .where(_belongs_to(scope), notices.c.case_id.is_not(None))
                    .distinct()
                )
            )
            conn.execute(
                signals.delete().where(
                    signals.c.case_id.in_(touched) | signals.c.other_case_id.in_(touched)
                )
            )
            deleted = conn.execute(notices.delete().where(_belongs_to(scope))).rowcount
            # 다른 계정의 소식을 묶은 이유에는 비교한 모든 사건의 내용이 있을 수 있고, 맞지 않는
            # 점에는 같은 사건의 내용이 있다.
            conn.execute(
                notices.update()
                .where(_same_person(scope.user_id, scope.assistant_id))
                .values(case_reason=None)
            )
            conn.execute(
                notices.update().where(notices.c.case_id.in_(touched)).values(mismatch=None)
            )
            return deleted
