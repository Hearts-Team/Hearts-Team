"""실행 가능한 업무의 우선순위와 워커 배정.

업무를 저장하고, 여러 워커가 급한 순서로 하나씩 나누어 가져가게 한다. 멈춘 워커의 업무를 되찾는
기능은 아직 없어, 실행 중에 꺼지면 RUNNING으로 남는다.
"""

from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.dialects import postgresql, sqlite

from app.contracts import Scope

from .columns import UtcDateTime
from .inbox import metadata


class Urgency(StrEnum):
    URGENT = "urgent"
    NORMAL = "normal"
    LOW = "low"


# 이 시간 안에 뒤따라온 급한 업무에게 순서를 양보한다. 그 뒤에 온 급한 업무보다는 먼저 실행되므로
# 급한 업무가 계속 들어와도 밀리기만 하지 않는다(임시값).
YIELDS = {
    Urgency.URGENT: timedelta(0),
    Urgency.NORMAL: timedelta(minutes=10),
    Urgency.LOW: timedelta(hours=1),
}


class State(StrEnum):
    # 때가 되지 않았거나 다른 업무가 끝나기를 기다린다.
    HELD = "held"
    # 지금 실행할 수 있다.
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


# 어떤 상태에서 바뀔 수 있는가. 여기에 없는 변화는 받지 않으므로 끝난 업무는 다시 바뀌지 않는다.
_FROM = {
    State.HELD: (State.RUNNING,),
    State.WAITING: (State.HELD,),
    State.RUNNING: (State.WAITING,),
    State.DONE: (State.RUNNING,),
    State.FAILED: (State.RUNNING,),
    State.CANCELLED: (State.HELD, State.WAITING),
    State.EXPIRED: (State.HELD, State.WAITING),
}
# 이 상태로 끝난 업무를 기다리던 업무는 실행할 수 없다.
_LOST = (State.FAILED, State.CANCELLED, State.EXPIRED)
# 다른 워커가 잠근 업무는 기다리지 않고 건너뛴다. key_share가 없으면, 다른 트랜잭션이 "이 업무를
# 기다린다"고 저장하는 동안에도 잠긴 것으로 보여 급한 업무를 건너뛴다.
_SKIP_LOCKED = {"skip_locked": True, "key_share": True}
# 기다림을 저장하는 트랜잭션이 하나씩 잡는 PostgreSQL 잠금의 번호. 다른 뜻은 없다.
_WAITS_LOCK = 0x70726F61

jobs = sa.Table(
    "proactivity_jobs",
    metadata,
    sa.Column("job_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    sa.Column("account_id", sa.Uuid),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("payload", sa.JSON, nullable=False),
    sa.Column("case_id", sa.Uuid),
    sa.Column("urgency", sa.String(16), nullable=False),
    sa.Column("state", sa.String(16), nullable=False),
    sa.Column("reason", sa.Text),
    sa.Column("added_at", UtcDateTime, nullable=False),
    sa.Column("run_after", UtcDateTime, nullable=False),
    sa.Column("expires_at", UtcDateTime),
    # WAITING이 될 때 한 번 정한다. 작은 것부터 꺼낸다.
    sa.Column("order_at", UtcDateTime),
    sa.Column("started_at", UtcDateTime),
    sa.Column("ended_at", UtcDateTime),
    sa.Index("ix_proactivity_jobs_case", "case_id"),
)
waits = sa.Table(
    "proactivity_job_waits",
    metadata,
    sa.Column("job_id", sa.ForeignKey(jobs.c.job_id), primary_key=True),
    sa.Column("waits_for", sa.ForeignKey(jobs.c.job_id), primary_key=True),
    sa.Index("ix_proactivity_job_waits_for", "waits_for"),
)


def _is(*states: State) -> sa.ColumnElement[bool]:
    # 값을 SQL에 직접 적어야 DB가 아래의 부분 인덱스를 쓸 수 있는지 안다. 밖에서 온 값은 넣지 않는다.
    return jobs.c.state.in_([sa.literal_column(f"'{state.value}'") for state in states])


# 끝난 업무가 쌓여도 느려지지 않도록 아직 시작하지 않은 업무만 담은 인덱스.
for _name, _columns, _states in (
    ("waiting", ("order_at", "job_id"), (State.WAITING,)),
    ("held", ("run_after",), (State.HELD,)),
    ("expires", ("expires_at",), (State.HELD, State.WAITING)),
):
    sa.Index(
        f"ix_proactivity_jobs_{_name}",
        *(jobs.c[column] for column in _columns),
        postgresql_where=_is(*_states),
        sqlite_where=_is(*_states),
    )


@dataclass(frozen=True, kw_only=True)
class Job:
    """맡길 업무 하나. 소식 판단처럼 이 모듈 안에서 끝나는 일도 업무로 다룬다."""

    scope: Scope
    # 무엇을 할지 정하는 이름. 내용은 payload에 ID로만 넣고, 실행할 때 최신 내용을 읽는다.
    kind: str
    payload: Mapping[str, JsonValue] = field(default_factory=dict)
    urgency: Urgency = Urgency.NORMAL
    # 어떤 사건 때문에 하는 일인가. 그 사건이 끝나면 cancel_case로 함께 뺀다.
    case_id: UUID | None = None
    # 이때부터 실행할 수 있다. 없으면 바로다.
    run_after: datetime | None = None
    # 이때까지 시작하지 못하면 필요 없는 업무다.
    expires_at: datetime | None = None
    # 먼저 끝나야 하는 업무.
    waits_for: Collection[UUID] = ()
    # 같은 ID로 다시 맡기면 한 번만 저장한다.
    job_id: UUID = field(default_factory=uuid4)


@dataclass(frozen=True)
class Status:
    state: State
    reason: str | None


def _job(row) -> Job:
    names = ("job_id", "kind", "payload", "case_id", "run_after", "expires_at")
    return Job(
        scope=Scope(**{name: row[name] for name in Scope.model_fields}),
        urgency=Urgency(row["urgency"]),
        **{name: row[name] for name in names},
    )


def _check_time(*times: datetime | None) -> None:
    if any(at is not None and at.tzinfo is None for at in times):
        raise ValueError("시각에 시간대가 있어야 합니다.")


def _change(state: State) -> sa.Update:
    """상태를 바꾸는 모든 수정은 여기서 시작한다. 확인과 변경을 한 번에 한다."""
    return jobs.update().where(_is(*_FROM[state])).values(state=state)


class JobQueue:
    def __init__(self, engine: sa.Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._engine = engine
        self._now = now

    @contextmanager
    def _begin(self) -> Iterator[sa.Connection]:
        with self._engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                # SQLite에는 행 잠금이 없다. 읽기 전부터 한 번에 하나만 쓰게 해, 읽고 바꾸는 사이에
                # 다른 워커가 끼어들지 못하게 한다.
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            yield conn

    def add(self, job: Job) -> bool:
        """업무를 저장한다. 이미 맡긴 업무면 그대로 두고 False를 돌려준다.

        오류 없이 끝나면 저장된 것이다. 오류가 나면 저장되지 않았으므로 다시 맡기면 된다.
        """
        _check_time(job.run_after, job.expires_at)
        now = self._now()
        run_after = max(now, job.run_after or now)
        ready = run_after <= now and not job.waits_for
        row = {
            "job_id": job.job_id,
            **job.scope.model_dump(),
            "kind": job.kind,
            "payload": dict(job.payload),
            "case_id": job.case_id,
            "urgency": job.urgency,
            "state": State.WAITING if ready else State.HELD,
            "added_at": now,
            "run_after": run_after,
            "expires_at": job.expires_at,
            "order_at": now + YIELDS[job.urgency] if ready else None,
        }
        with self._begin() as conn:
            insert = {"postgresql": postgresql.insert, "sqlite": sqlite.insert}[conn.dialect.name]
            # 바뀐 줄 수는 PostgreSQL에서 알 수 없다(-1). 저장한 줄을 돌려받아 새 업무인지 안다.
            stored = conn.scalar(
                insert(jobs).values(row).on_conflict_do_nothing().returning(jobs.c.job_id)
            )
            if stored:
                self._wait(conn, job.job_id, job.waits_for)
            return stored is not None

    def take(self) -> Job | None:
        """지금 실행할 수 있는 업무 가운데 가장 급한 것을 RUNNING으로 바꿔 돌려준다.

        여러 워커가 동시에 불러도 서로 다른 업무를 받는다. 다른 워커가 가져가는 중인 업무는 기다리지
        않고 다음 업무를 고르므로, 한 워커가 느려져도 나머지는 멈추지 않는다.
        """
        now = self._now()
        with self._begin() as conn:
            self._tidy(conn, now)
        first = (
            sa.select(jobs.c.job_id)
            .where(
                _is(State.WAITING),
                # 정리할 때 다른 워커가 잠가 건너뛴 업무는 기한이 지났어도 아직 WAITING일 수 있다.
                sa.or_(jobs.c.expires_at.is_(None), jobs.c.expires_at > now),
            )
            .order_by(jobs.c.order_at, jobs.c.job_id)
            .limit(1)
            .with_for_update(**_SKIP_LOCKED)
        )
        with self._begin() as conn:
            row = conn.execute(
                _change(State.RUNNING)
                .where(jobs.c.job_id == first.scalar_subquery())
                .values(started_at=now)
                .returning(jobs)
            ).mappings()
            found = row.one_or_none()
        return _job(found) if found else None

    def finish(self, job_id: UUID) -> bool:
        """실행을 마쳤다. 이 업무를 기다리던 업무는 다음 take부터 실행할 수 있다.

        실행 중인 업무가 아니면 아무것도 바꾸지 않고 False를 돌려준다. 아래의 함수들도 같다.
        """
        return self._close(State.DONE, jobs.c.job_id == job_id) == 1

    def fail(self, job_id: UUID, reason: str) -> bool:
        """실행하지 못했다. 이 업무를 기다리던 업무도 다음 take에서 뺀다."""
        return self._close(State.FAILED, jobs.c.job_id == job_id, reason) == 1

    def hold(
        self, job_id: UUID, run_after: datetime | None = None, waits_for: Collection[UUID] = ()
    ) -> bool:
        """실행 중인 업무를 멈추고, 그때가 되고 waits_for가 모두 끝나면 처음부터 다시 실행한다.

        하위 업무를 워커 안에서 기다리면 워커가 모두 기다리기만 할 수 있어, 자리를 비우고 기다린다.
        """
        _check_time(run_after)
        now = self._now()
        change = _change(State.HELD).where(jobs.c.job_id == job_id)
        with self._begin() as conn:
            if waits_for and conn.dialect.name == "postgresql":
                # 두 업무가 동시에 서로를 기다리기 시작하면 상대가 아직 커밋하지 않은 기다림을 볼 수
                # 없다. 하나씩 저장해 뒤에 온 쪽이 앞의 것을 보고 거절하게 한다. 새로 맡기는 업무는
                # 아무도 아직 기다리지 않으므로 add에는 필요 없다.
                conn.execute(sa.select(sa.func.pg_advisory_xact_lock(_WAITS_LOCK)))
            held = conn.execute(change.values(run_after=max(now, run_after or now)))
            if held.rowcount:
                self._wait(conn, job_id, waits_for)
            return bool(held.rowcount)

    def cancel(self, job_id: UUID, reason: str) -> bool:
        """아직 시작하지 않은 업무를 뺀다. 이미 실행 중이면 멈추지 못한다."""
        return self._close(State.CANCELLED, jobs.c.job_id == job_id, reason) == 1

    def cancel_case(self, case_id: UUID, reason: str) -> int:
        """그 사건 때문에 하려던 업무 가운데 아직 시작하지 않은 것을 모두 빼고 그 수를 돌려준다."""
        return self._close(State.CANCELLED, jobs.c.case_id == case_id, reason)

    def status(self, job_id: UUID) -> Status | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                sa.select(jobs.c.state, jobs.c.reason).where(jobs.c.job_id == job_id)
            ).one_or_none()
        return row and Status(State(row.state), row.reason)

    def _close(self, state: State, which: sa.ColumnElement[bool], reason: str | None = None) -> int:
        with self._begin() as conn:
            found = sa.select(jobs.c.job_id).where(which, _is(*_FROM[state]))
            return self._end(conn, state, found, reason, self._now())

    @staticmethod
    def _end(
        conn: sa.Connection, state: State, found: sa.Select, reason: str | None, now: datetime
    ) -> int:
        ids = conn.scalars(found).all()
        change = _change(state).where(jobs.c.job_id == sa.bindparam("one"))
        values = {"reason": reason, "ended_at": now, "order_at": None}
        # 여럿을 바꿀 때는 모두 번호 순서로 잠가야 서로 기다리지 않는다. 정렬을 DB에 맡기면 끝난
        # 업무까지 번호 순서로 훑을 수 있어 여기서 한다.
        return sum(
            conn.execute(change.values(values), {"one": one}).rowcount for one in sorted(ids)
        )

    @staticmethod
    def _wait(conn: sa.Connection, job_id: UUID, waits_for: Collection[UUID]) -> None:
        """기다릴 업무를 저장한다. 영원히 끝나지 않을 기다림이면 오류를 내 모두 되돌린다."""
        if not (targets := set(waits_for)):
            return
        known = set(conn.scalars(sa.select(jobs.c.job_id).where(jobs.c.job_id.in_(targets))))
        if known != targets:
            raise ValueError("맡긴 적이 없는 업무를 기다릴 수 없습니다.")
        # targets가 기다리는 업무를 끝까지 따라가 이 업무가 나오면 서로 기다리게 된다.
        chain = sa.select(jobs.c.job_id).where(jobs.c.job_id.in_(targets)).cte(recursive=True)
        chain = chain.union(
            sa.select(waits.c.waits_for).join(chain, waits.c.job_id == chain.c.job_id)
        )
        if conn.scalar(sa.select(chain.c.job_id).where(chain.c.job_id == job_id)):
            raise ValueError("업무가 서로 끝나기를 기다리게 됩니다.")
        old = set(conn.scalars(sa.select(waits.c.waits_for).where(waits.c.job_id == job_id)))
        if new := targets - old:
            conn.execute(waits.insert(), [{"job_id": job_id, "waits_for": one} for one in new])

    def _tidy(self, conn: sa.Connection, now: datetime) -> None:
        """시간이 지나거나 다른 업무가 끝나 달라진 것을 반영한다.

        여러 워커가 동시에 한다. 다른 워커가 잠근 업무는 그 워커에게 맡기고 건너뛴다. 기다리지 않으므로
        잠그는 순서가 달라도 교착 상태가 생기지 않는다.
        """

        def lock(*which: sa.ColumnElement[bool]) -> sa.Select:
            return sa.select(jobs.c.job_id).where(*which).with_for_update(**_SKIP_LOCKED)

        prior = jobs.alias()
        prior_of = (
            sa.select(prior.c.state)
            .join(waits, waits.c.waits_for == prior.c.job_id)
            .where(waits.c.job_id == jobs.c.job_id)
        )
        late = lock(jobs.c.expires_at <= now, _is(*_FROM[State.EXPIRED]))
        self._end(conn, State.EXPIRED, late, "기한이 지남", now)
        blocked = lock(_is(State.HELD), prior_of.where(prior.c.state.in_(_LOST)).exists())
        # 뺀 업무를 기다리던 업무도 빼야 하므로 더 없을 때까지 되풀이한다.
        while self._end(conn, State.CANCELLED, blocked, "먼저 할 업무를 마치지 못함", now):
            pass
        can_run = (
            _is(State.HELD),
            jobs.c.run_after <= now,
            ~prior_of.where(prior.c.state != State.DONE).exists(),
        )
        if not (locked := conn.scalars(lock(*can_run)).all()):
            return
        # 찾는 동안 다른 워커가 꺼냈다가 다시 미뤘을 수 있다. 잠근 뒤에는 바뀌지 않으므로 다시 읽는다.
        ended = prior_of.with_only_columns(sa.func.max(prior.c.ended_at)).scalar_subquery()
        ready = conn.execute(
            sa.select(
                jobs.c.job_id, jobs.c.urgency, jobs.c.run_after, ended.label("prior_ended")
            ).where(jobs.c.job_id.in_(locked), *can_run)
        ).all()
        change = _change(State.WAITING).where(jobs.c.job_id == sa.bindparam("one"))
        for row in sorted(ready, key=lambda row: row.job_id):
            # 실행할 수 있게 된 때부터 기다린 것으로 센다. 맡긴 때부터 세면 오래전에 예약한 업무가
            # 급한 업무를 앞지르고, 지금부터 세면 프로그램이 꺼져 있던 동안 기다린 것이 사라진다.
            since = max(row.run_after, row.prior_ended or row.run_after)
            conn.execute(
                change.values(order_at=since + YIELDS[Urgency(row.urgency)]), {"one": row.job_id}
            )
