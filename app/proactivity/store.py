"""제안, 기기, 보낼 알림을 저장하고 찾고 바꾼다.

알릴지 판단하는 일과 푸시를 보내는 일은 하지 않는다. 표의 소유자는 사용자와 비서다. 연결 계정은
제안을 만들 때와 앱이 조회할 때 다를 수 있어 소유자로 쓰지 않는다.

푸시 토큰과 제안 문장이 오류 로그에 남지 않도록 엔진은 hide_parameters=True로 만든다.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Literal, get_args
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from app.contracts import DeviceRegistration, Proposal, PushNotification, Scope
from app.contracts.proactivity import ConflictRef, HoldReason, HoldStatus, ProposalSource

from .columns import UtcDateTime

# 한 번의 전송 시도가 기기를 맡는 시간. 이보다 뒤로 미룬 시도는 이미 끝났다.
CLAIM_TIME = timedelta(seconds=30)
# 기억할 순번의 수. 넘으면 가장 오래전에 처리한 것부터 잊는다.
_MAX_ORDERS = 10_000
# 표를 바꾸면 migrations/에 리비전을 추가한다. inbox.py의 표는 마이그레이션이 없어 따로 둔다.
metadata = sa.MetaData()
devices = sa.Table(
    "proactivity_devices",
    metadata,
    # 앱을 설치할 때마다 붙는 번호. 다시 등록해도 한 줄만 남는다.
    sa.Column("device_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    sa.Column("platform", sa.Text, nullable=False),
    sa.Column("push_token", sa.Text),
)
proposals = sa.Table(
    "proactivity_proposals",
    metadata,
    sa.Column("proposal_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    # 어떤 소식 때문에 만들었는가.
    sa.Column("event_id", sa.Uuid, nullable=False),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("message", sa.Text, nullable=False),
    sa.Column("expires_at", UtcDateTime, nullable=False),
    # 근거. 충돌이면 겹친 일정, 마감이면 그 시각이다.
    sa.Column("conflict_account_id", sa.Uuid),
    sa.Column("conflict_event_id", sa.Text),
    sa.Column("conflict_revision", sa.Text),
    sa.Column("deadline", UtcDateTime),
    # 비어 있으면 아직 해결되지 않았다.
    sa.Column("resolved_at", UtcDateTime),
    # 같은 일을 다시 제안하면 번호가 같다. 해결과 보류는 이 번호가 같은 제안을 모두 보고 판단한다.
    sa.Column("problem_id", sa.Uuid, nullable=False),
    # 그 일을 처음 알린 소식의 시각. 다시 제안해도 늦춰지지 않는다.
    sa.Column("problem_started_at", UtcDateTime),
    # 원인이 된 소식의 업무명과 시각. 문자 원문은 받지도 저장하지도 않는다.
    sa.Column("source", sa.JSON(none_as_null=True)),
    # 겹친 예약의 시작. 마감 제안이면 비어 있다.
    sa.Column("starts_at", UtcDateTime),
    # 이때까지 같은 일을 다시 제안할 수 있고, 이때까지 근거를 조회할 수 있다.
    sa.Column("reoffer_until", UtcDateTime),
    sa.Column("reference_until", UtcDateTime),
    # Runtime이 맡았으면 그 사유, 예약처와 말하지 못하고 놓았으면 released. 비어 있으면 맡긴 적이 없다.
    sa.Column("hold", sa.Text),
    # 한 소식으로는 한 번만 제안한다.
    sa.Index("ux_proactivity_proposals_event", "user_id", "assistant_id", "event_id", unique=True),
)
pushes = sa.Table(
    "proactivity_pushes",
    metadata,
    # 다섯 열을 합친 것이 기본 키다. 같은 알림은 한 번만 저장된다.
    sa.Column("user_id", sa.Uuid, primary_key=True),
    sa.Column("assistant_id", sa.Uuid, primary_key=True),
    sa.Column("kind", sa.Text, primary_key=True),
    # 종류에 따라 proposal_id, approval_id, run_id.
    sa.Column("reference_id", sa.Uuid, primary_key=True),
    # 결과 알림의 버전은 1부터다. 버전이 없는 알림은 0으로 둔다. 기본 키에는 빈 값을 넣을 수 없다.
    sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("expires_at", UtcDateTime, nullable=False),
    # 서버가 전달을 맡은 시각.
    sa.Column("accepted_at", UtcDateTime, nullable=False),
    # 비어 있으면 아직 보내지 않았다. 휴대폰에 도착한 시각은 알 수 없다.
    sa.Column("sent_at", UtcDateTime),
)


receipts = sa.Table(
    "proactivity_receipts",
    metadata,
    sa.Column("event_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    sa.Column("notification_id", sa.Uuid, nullable=False),
    sa.Column("digest", sa.String(64), nullable=False),
    sa.Column("occurred_at", UtcDateTime, nullable=False),
    sa.Column("calendar_id", sa.Uuid, nullable=False),
    sa.Column("revision", sa.Uuid, nullable=False),
    sa.Column("periods", sa.JSON, nullable=False),
    sa.Column("review_at", UtcDateTime),
    sa.Column("expires_at", UtcDateTime, nullable=False),
    sa.Index("ix_receipts_notification", "user_id", "assistant_id", "notification_id"),
    sa.Index("ix_receipts_review", "review_at"),
    sa.Index("ix_receipts_expiry", "expires_at"),
)
accepted_devices = sa.Table(
    "proactivity_device_acceptance",
    metadata,
    sa.Column("user_id", sa.Uuid, primary_key=True),
    sa.Column("assistant_id", sa.Uuid, primary_key=True),
    sa.Column("device_id", sa.Uuid, primary_key=True),
    sa.Column("kind", sa.Text, primary_key=True),
    sa.Column("reference_id", sa.Uuid, primary_key=True),
    sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("expires_at", UtcDateTime, nullable=False),
)
device_claims = sa.Table(
    "proactivity_device_claims",
    metadata,
    sa.Column("user_id", sa.Uuid, primary_key=True),
    sa.Column("assistant_id", sa.Uuid, primary_key=True),
    sa.Column("device_id", sa.Uuid, primary_key=True),
    sa.Column("kind", sa.Text, primary_key=True),
    sa.Column("reference_id", sa.Uuid, primary_key=True),
    sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("attempt", sa.Uuid, nullable=False, unique=True),
    sa.Column("retry_at", UtcDateTime, nullable=False),
    sa.Index("ix_device_claims_retry", "retry_at"),
)


@dataclass(frozen=True)
class Device:
    device_id: UUID
    platform: str
    push_token: str | None = field(repr=False)


@dataclass(frozen=True)
class StoredProposal:
    proposal: Proposal
    event_id: UUID
    conflict: ConflictRef | None
    deadline: datetime | None
    resolved_at: datetime | None


@dataclass(frozen=True)
class ProposalRecord:
    """같은 일인지 비교하고 근거를 돌려줄 때 쓰는 나머지까지 담은 제안.

    Runtime은 확인하는 동안 StoredProposal이 그대로인지 비교하므로, 보류처럼 그사이에 바뀔 수 있는
    값을 거기에 넣지 않는다.
    """

    saved: StoredProposal
    problem_id: UUID
    problem_started_at: datetime | None = None
    source: ProposalSource | None = None
    starts_at: datetime | None = None
    reoffer_until: datetime | None = None
    reference_until: datetime | None = None
    hold: HoldReason | Literal["released"] | None = None
    # 문자가 부른 이름. 모델이 같은 예약이라고 답한 일정이 있으면 제안은 그 일정의 이름으로 해서 서로 다르다.
    # 접수를 함께 읽었을 때만 채우므로, 같은 제안인지 견줄 때는 보지 않는다.
    called: str | None = field(default=None, compare=False)

    @property
    def about(self) -> datetime | None:
        """무엇에 대한 제안인가. 마감이면 그 시각, 충돌이면 예약의 시작이다."""
        return self.saved.deadline or self.starts_at


@dataclass(frozen=True)
class StoredPush:
    scope: Scope
    push: PushNotification
    result_version: int | None


def _owned(table: sa.Table, scope: Scope) -> sa.ColumnElement[bool]:
    return sa.and_(table.c.user_id == scope.user_id, table.c.assistant_id == scope.assistant_id)


def _owner(scope: Scope) -> dict[str, UUID]:
    return {"user_id": scope.user_id, "assistant_id": scope.assistant_id}


def _insert(conn: sa.Connection, table: sa.Table):
    return {"postgresql": postgresql.insert, "sqlite": sqlite.insert}[conn.dialect.name](table)


def _proposal(row) -> StoredProposal:
    conflict = None
    if row["conflict_event_id"] is not None:
        conflict = ConflictRef(
            account_id=row["conflict_account_id"],
            event_id=row["conflict_event_id"],
            revision=row["conflict_revision"],
        )
    return StoredProposal(
        proposal=Proposal(**{name: row[name] for name in Proposal.model_fields}),
        conflict=conflict,
        **{name: row[name] for name in ("event_id", "deadline", "resolved_at")},
    )


def _record(row) -> ProposalRecord:
    source = row["source"]
    # 접수를 함께 읽었을 때만 있다.
    heard = (row.get("periods") or {}).get("facts")
    names = ("problem_id", "problem_started_at", "starts_at", "reoffer_until", "reference_until")
    return ProposalRecord(
        saved=_proposal(row),
        source=source and ProposalSource.model_validate(source),
        hold=row["hold"],
        called=heard and heard["subject"],
        **{name: row[name] for name in names},
    )


class OutdatedRequest(Exception):
    """같은 기기의 더 나중 요청이나 순번이 같은 다른 등록을 이미 처리했다. sequence는 그 순번이다."""

    def __init__(self, sequence: int):
        super().__init__(sequence)
        self.sequence = sequence


class Store:
    """오류 없이 끝난 저장은 서버가 꺼져도 남는다. 오류가 나면 그 호출은 아무것도 저장하지 않는다."""

    def __init__(self, engine: sa.Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._engine = engine
        self._now = now
        self._orders: dict[tuple[UUID, ...], tuple[int, bool]] = {}
        self._ordering = Lock()

    def register_device(
        self, scope: Scope, device_id: UUID, registration: DeviceRegistration
    ) -> None:
        """이미 있는 기기면 최신 정보로 바꾼다.

        주인도 함께 바꾼다. 토큰만 바꾸면 같은 휴대폰에 새로 로그인한 사람이 이전 사람의 알림을 받는다.
        로그아웃보다 먼저 보낸 등록이 늦게 도착했거나, 이미 처리한 순번으로 다른 내용을 보냈으면
        OutdatedRequest를 낸다.
        """
        values = _owner(scope) | {
            "platform": registration.platform,
            "push_token": registration.push_token,
        }
        # 늦게 도착한 등록이면 미룬 알림을 건드리기 전에 멈춘다. 같은 사용자의 전송 기록과는 차례로 처리한다.
        with self._in_order(scope, device_id, registration.sequence), self._turn(scope) as conn:
            same = sa.select(devices.c.device_id).filter_by(device_id=device_id, **values)
            if conn.scalar(same) is None:
                # 백업을 복원한 앱은 이미 쓴 순번을 다른 등록에 또 쓸 수 있다. 둘 중 무엇이 나중인지 알 수
                # 없으므로 바꾸지 않고, 더 큰 순번으로 다시 보내게 한다.
                if registration.sequence and self._orders.get((device_id,)) == (
                    registration.sequence,
                    False,
                ):
                    raise OutdatedRequest(registration.sequence)
                # 이전 등록에서 미룬 알림을 새 토큰으로 바로 보낸다. 앞사람이 미룬 것도 함께 지운다.
                # 아직 보내는 중일 수 있는 시도는 남겨 두 번 보내지 않는다.
                conn.execute(
                    device_claims.delete().where(
                        device_claims.c.device_id == device_id,
                        device_claims.c.retry_at > self._now() + CLAIM_TIME,
                    )
                )
            # 앱 재설치 뒤 토큰만 같아도 이전 설치·소유자에게 같은 푸시를 보내지 않는다.
            if registration.push_token:
                if conn.dialect.name == "postgresql":
                    token_key = sa.func.hashtextextended(registration.push_token, 1)
                    conn.execute(sa.select(sa.func.pg_advisory_xact_lock(token_key)))
                conn.execute(
                    devices.delete().where(
                        devices.c.device_id != device_id,
                        devices.c.platform == registration.platform,
                        devices.c.push_token == registration.push_token,
                    )
                )
            conn.execute(
                _insert(conn, devices)
                .values(device_id=device_id, **values)
                .on_conflict_do_update(index_elements=[devices.c.device_id], set_=values)
            )

    def unregister_device(self, scope: Scope, device_id: UUID, sequence: int | None = None) -> bool:
        """토큰까지 지운다. 본인의 기기가 아니거나 이미 없으면 False를 돌려준다."""
        mine = sa.and_(_owned(devices, scope), devices.c.device_id == device_id)
        order = self._in_order(scope, device_id, sequence, removing=True)
        with order, self._engine.begin() as conn:
            return conn.execute(devices.delete().where(mine)).rowcount == 1

    def registered(self, scope: Scope, device_id: UUID) -> bool:
        mine = sa.and_(_owned(devices, scope), devices.c.device_id == device_id)
        with self._engine.connect() as conn:
            return conn.scalar(sa.select(devices.c.device_id).where(mine)) is not None

    def devices(self, scope: Scope) -> list[Device]:
        query = sa.select(devices.c.device_id, devices.c.platform, devices.c.push_token)
        query = query.where(_owned(devices, scope)).order_by(devices.c.device_id)
        with self._engine.connect() as conn:
            return [Device(**row) for row in conn.execute(query).mappings()]

    def add_proposal(
        self,
        scope: Scope,
        proposal: Proposal,
        event_id: UUID,
        *,
        conflict: ConflictRef | None = None,
        deadline: datetime | None = None,
    ) -> None:
        """제안과 그 제안을 알릴 푸시를 함께 저장한다.

        제안만 남으면 이미 제안한 일로 보고 건너뛰어 사용자가 끝내 알림을 받지 못한다.
        """
        if deadline is not None and deadline.utcoffset() is None:
            raise ValueError("마감 시각에 시간대가 있어야 합니다.")
        saved = StoredProposal(proposal, event_id, conflict, deadline, None)
        with self._turn(scope) as conn:
            self._add(conn, scope, ProposalRecord(saved, problem_id=proposal.proposal_id))

    def offered(self, scope: Scope, event_id: UUID) -> bool:
        """이 소식으로 이미 제안했는가."""
        query = sa.select(proposals.c.proposal_id).where(
            _owned(proposals, scope), proposals.c.event_id == event_id
        )
        with self._engine.connect() as conn:
            return conn.scalar(query) is not None

    def related(
        self, scope: Scope, event_id: UUID, kind: str, about: datetime
    ) -> list[ProposalRecord]:
        """새로 제안하기 전에 비교할 것. 이 소식으로 만든 제안과, 같은 종류이면서 예약이나 마감이
        앞뒤 하루 안에 있는 제안이다. 해결됐거나 기간이 지난 것도 돌려준다.
        """
        with self._engine.connect() as conn:
            return self._related(conn, scope, event_id, kind, about)

    def entrusted(self, scope: Scope, resource_id: str) -> bool:
        """이 항목의 제안 가운데 맡은 채인 것이 있는가. 그 뒤 항목을 옮겼거나 그 제안이 해결됐어도 센다."""
        query = sa.select(proposals.c.proposal_id).where(
            _owned(proposals, scope),
            proposals.c.source["resource_id"].as_string() == resource_id,
            proposals.c.hold.in_(get_args(HoldReason)),
        )
        with self._engine.connect() as conn:
            return conn.scalar(query.limit(1)) is not None

    def offer(
        self,
        scope: Scope,
        record: ProposalRecord,
        seen: list[ProposalRecord],
        *,
        announce: bool = True,
    ) -> bool:
        """비교한 뒤로 바뀐 것이 없을 때만 제안과 푸시를 저장한다.

        seen은 related에서 받아 비교에 쓴 목록이다. 그사이 다른 소식이 제안했거나 해결, 보류됐으면
        저장하지 않고 False를 돌려준다. 부른 쪽은 다시 비교한다. 사용자가 보고 있는 화면에서 만든
        제안이면 announce를 끄고 푸시 없이 저장한다.
        """
        saved = record.saved
        with self._turn(scope) as conn:
            kind = saved.proposal.kind
            if self._related(conn, scope, saved.event_id, kind, record.about) != seen:
                return False
            self._add(conn, scope, record, announce=announce)
            return True

    def get_proposal(self, scope: Scope, proposal_id: UUID) -> StoredProposal | None:
        """없거나 본인의 것이 아니면 None을 돌려준다. 해결됐거나 기간이 지난 제안도 돌려준다."""
        found = self._proposals(scope, proposals.c.proposal_id == proposal_id)
        return found[0] if found else None

    def open_proposals(self, scope: Scope) -> list[StoredProposal]:
        """해결되지 않았고 유효기간이 남은 제안."""
        return self._proposals(
            scope, proposals.c.resolved_at.is_(None), proposals.c.expires_at > self._now()
        )

    def resolve_proposal(self, scope: Scope, proposal_id: UUID) -> bool:
        """처음 해결됐을 때만 시각을 남긴다. 바꾼 것이 없으면 False를 돌려준다.

        처리하는 동안 고친 같은 항목으로 또 만든 제안도 함께 해결로 적는다. 남겨 두면 끝낸 일을 한 번 더 하게
        되고, 닫기만 하면 같은 문자가 또 왔을 때 돕지 못한 일로 보아 다시 제안한다.
        """
        now, p = self._now(), proposals.c
        waiting = sa.and_(_owned(proposals, scope), p.resolved_at.is_(None))
        change = proposals.update().where(waiting, p.proposal_id == proposal_id)
        with self._turn(scope) as conn:
            done = conn.execute(
                change.values(resolved_at=now).returning(p.kind, p.source, p.deadline, p.starts_at)
            ).one_or_none()
            if done and done.source:
                same = (
                    p.kind == done.kind,
                    p.source["resource_id"].as_string() == done.source["resource_id"],
                    p.deadline == done.deadline,
                    p.starts_at == done.starts_at,
                )
                # 이미 확인을 맡긴 제안은 그 확인에서 끝낸다.
                others = proposals.update().where(waiting, p.hold.is_(None), *same)
                conn.execute(others.values(resolved_at=now))
            return done is not None

    def expire_proposal(self, scope: Scope, proposal_id: UUID) -> None:
        """더 답할 수 없게 지금 닫는다. 해결된 것은 아니므로 같은 일을 다시 제안할 수 있다."""
        now = self._now()
        change = proposals.update().where(
            _owned(proposals, scope),
            proposals.c.proposal_id == proposal_id,
            proposals.c.resolved_at.is_(None),
            proposals.c.expires_at > now,
        )
        with self._turn(scope) as conn:
            conn.execute(change.values(expires_at=now))

    def problem(self, scope: Scope, proposal_id: UUID) -> list[ProposalRecord]:
        """이 제안과 같은 일에 대한 제안 모두. 마지막 것이 지금의 제안이다. 없으면 비어 있다."""
        with self._engine.connect() as conn:
            return self._problem(conn, scope, proposal_id)

    def hold_problem(
        self, scope: Scope, proposal_id: UUID, problem_id: UUID, reason: HoldReason
    ) -> HoldStatus:
        """같은 일을 다시 제안하지 않게 한다. 여러 번 불러도 결과가 같다.

        맡았는지 모르는 상태(uncertain)는 나중에 맡았다는 답(accepted)이 와도 풀지 않는다.
        """
        with self._turn(scope) as conn:
            records = self._problem(conn, scope, proposal_id)
            until = records[-1].reference_until if records else None
            if (
                until is None
                or until <= self._now()
                or records[-1].problem_id != problem_id
                or any(record.saved.resolved_at for record in records)
            ):
                return "stale"
            holds = {record.hold for record in records}
            if "released" in holds:
                return "stale"
            if holds & {reason, "uncertain"}:
                return "already_held"
            conn.execute(
                proposals.update()
                .where(_owned(proposals, scope), proposals.c.proposal_id == proposal_id)
                .values(hold=reason)
            )
            return "held"

    def release_proposal(self, scope: Scope, proposal_id: UUID) -> None:
        """Runtime이 예약처와 말하지 못하고 끝낸 제안을 닫고 보류를 푼다. 같은 일을 다시 제안할 수 있다.

        비우지 않고 놓았다고 적는다. 끝나기 전에 보낸 보류가 뒤늦게 저장돼도 다시 막지 못한다. 해결된
        제안과 맡았는지 모르는 상태(uncertain)는 건드리지 않는다. 여러 번 불러도 결과가 같다.
        """
        now = self._now()
        change = proposals.update().where(
            _owned(proposals, scope),
            proposals.c.proposal_id == proposal_id,
            proposals.c.resolved_at.is_(None),
            sa.or_(proposals.c.hold.is_(None), proposals.c.hold == "accepted"),
        )
        ended = sa.case(
            (proposals.c.expires_at > now, sa.literal(now, UtcDateTime)),
            else_=proposals.c.expires_at,
        )
        with self._turn(scope) as conn:
            conn.execute(change.values(hold="released", expires_at=ended))

    def add_push(
        self, scope: Scope, push: PushNotification, *, result_version: int | None = None
    ) -> bool:
        """보낼 알림을 저장한다. 같은 알림이 이미 있으면 그대로 두고 False를 돌려준다."""
        if (push.kind == "result") != (result_version is not None):
            raise ValueError("결과 알림에만 버전이 필요합니다.")
        if result_version is not None and result_version < 1:
            raise ValueError("결과 버전은 1부터입니다.")
        with self._engine.begin() as conn:
            return self.queue_push(conn, scope, push, result_version)

    def queue_push(
        self,
        conn: sa.Connection,
        scope: Scope,
        push: PushNotification,
        result_version: int | None = None,
    ) -> bool:
        """다른 표와 함께 저장할 때 쓴다. 부른 쪽의 트랜잭션에 넣는다."""
        added = conn.scalar(
            _insert(conn, pushes)
            .values(self._push_row(scope, push, result_version))
            .on_conflict_do_nothing()
            .returning(pushes.c.reference_id)
        )
        return added is not None

    def unsent_pushes(self) -> list[StoredPush]:
        """아직 보내지 않았고 유효기간이 남은 모든 사용자의 알림. 먼저 맡은 것부터 돌려준다."""
        query = (
            sa.select(pushes)
            .where(pushes.c.sent_at.is_(None), pushes.c.expires_at > self._now())
            .order_by(pushes.c.accepted_at, pushes.c.reference_id, pushes.c.result_version)
        )
        with self._engine.connect() as conn:
            return [
                StoredPush(
                    scope=Scope(user_id=row["user_id"], assistant_id=row["assistant_id"]),
                    push=PushNotification(
                        **{name: row[name] for name in PushNotification.model_fields}
                    ),
                    result_version=row["result_version"] or None,
                )
                for row in conn.execute(query).mappings()
            ]

    def mark_sent(self, stored: StoredPush) -> bool:
        """보냈다고 표시한다. 이미 표시했거나 없는 알림이면 False를 돌려준다."""
        change = pushes.update().where(
            _owned(pushes, stored.scope),
            pushes.c.kind == stored.push.kind,
            pushes.c.reference_id == stored.push.reference_id,
            pushes.c.result_version == (stored.result_version or 0),
            pushes.c.sent_at.is_(None),
        )
        with self._engine.begin() as conn:
            return conn.execute(change.values(sent_at=self._now())).rowcount == 1

    @contextmanager
    def _in_order(
        self, scope: Scope, device_id: UUID, sequence: int | None, *, removing: bool = False
    ) -> Iterator[None]:
        """나중에 보낸 요청을 처리했으면 먼저 보낸 요청을 막는다. 순번이 없는 요청은 막지 않는다.

        지금 주인이 아닌 사람의 해제는 그 사람의 순번으로만 기억한다. 그 사람이 먼저 보낸 등록은
        막지만, 아무리 큰 순번이어도 주인의 요청은 막지 못한다.

        해제하면 기기의 행이 없어지므로 순번은 메모리에 둔다. 서버를 다시 켜면 잊으므로, 켜기 전에
        해제한 기기의 옛 등록이 켠 뒤에 도착하면 막지 못한다. 서버가 한 프로세스일 때만 맞다.
        """
        if sequence is None:
            yield
            return
        # 주인을 확인해 저장할 때까지 같은 기기의 다른 요청이 끼어들지 못한다.
        with self._ordering:
            # 순번이 같으면 해제를 나중 요청으로 본다.
            order = (sequence, removing)
            # 연결 계정은 로그인할 때마다 다를 수 있어 사람을 구분하는 데 쓰지 않는다.
            keys = [(device_id, scope.user_id, scope.assistant_id)]
            if not removing or self.registered(scope, device_id):
                keys.insert(0, (device_id,))
            latest = max(self._orders.get(key, order) for key in keys)
            if order < latest:
                raise OutdatedRequest(latest[0])
            yield
            # 저장하지 못한 요청은 기억하지 않는다.
            self._orders.pop(keys[0], None)
            self._orders[keys[0]] = order
            if len(self._orders) > _MAX_ORDERS:
                del self._orders[next(iter(self._orders))]

    @contextmanager
    def _turn(self, scope: Scope) -> Iterator[sa.Connection]:
        """같은 사용자의 제안은 차례로 저장한다. 비교하고 저장하는 사이에 다른 제안이 끼어들지 못한다."""
        with self._engine.begin() as conn:
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                owner = f"proactivity:{scope.user_id}:{scope.assistant_id}"
                key = sa.func.hashtextextended(owner, 0)
                conn.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))
            yield conn

    def _add(
        self, conn: sa.Connection, scope: Scope, record: ProposalRecord, *, announce: bool = True
    ) -> None:
        saved, proposal = record.saved, record.saved.proposal
        row = _owner(scope) | proposal.model_dump()
        row |= {name: getattr(saved, name) for name in ("event_id", "deadline", "resolved_at")}
        names = ("problem_id", "problem_started_at", "starts_at", "reoffer_until")
        row |= {name: getattr(record, name) for name in (*names, "reference_until", "hold")}
        row["source"] = record.source and record.source.model_dump(mode="json")
        if saved.conflict:
            values = saved.conflict.model_dump()
            row |= {f"conflict_{name}": value for name, value in values.items()}
        push = PushNotification(
            kind="proposal", reference_id=proposal.proposal_id, expires_at=proposal.expires_at
        )
        conn.execute(proposals.insert().values(row))
        if announce:
            conn.execute(pushes.insert().values(self._push_row(scope, push, None)))

    def _related(
        self, conn: sa.Connection, scope: Scope, event_id: UUID, kind: str, about: datetime
    ) -> list[ProposalRecord]:
        day = timedelta(days=1)
        near = sa.func.coalesce(proposals.c.deadline, proposals.c.starts_at, type_=UtcDateTime)
        heard = sa.and_(_owned(receipts, scope), receipts.c.event_id == proposals.c.event_id)
        query = sa.select(proposals, receipts.c.periods).select_from(
            proposals.outerjoin(receipts, heard)
        )
        query = query.where(
            _owned(proposals, scope),
            sa.or_(
                proposals.c.event_id == event_id,
                sa.and_(proposals.c.kind == kind, near.between(about - day, about + day)),
            ),
        )
        query = query.order_by(proposals.c.expires_at, proposals.c.proposal_id)
        return [_record(row) for row in conn.execute(query).mappings()]

    def _problem(
        self, conn: sa.Connection, scope: Scope, proposal_id: UUID
    ) -> list[ProposalRecord]:
        same = sa.select(proposals.c.problem_id).where(
            _owned(proposals, scope), proposals.c.proposal_id == proposal_id
        )
        query = sa.select(proposals).where(
            _owned(proposals, scope), proposals.c.problem_id == same.scalar_subquery()
        )
        # 앞의 제안이 끝난 뒤에만 다시 제안하므로 유효기간의 순서가 제안한 순서다.
        query = query.order_by(proposals.c.expires_at, proposals.c.proposal_id)
        return [_record(row) for row in conn.execute(query).mappings()]

    def _push_row(self, scope: Scope, push: PushNotification, result_version: int | None) -> dict:
        return (
            _owner(scope)
            | push.model_dump()
            | {"result_version": result_version or 0, "accepted_at": self._now()}
        )

    def _proposals(self, scope: Scope, *conditions) -> list[StoredProposal]:
        query = sa.select(proposals).where(_owned(proposals, scope), *conditions)
        query = query.order_by(proposals.c.expires_at, proposals.c.proposal_id)
        with self._engine.connect() as conn:
            return [_proposal(row) for row in conn.execute(query).mappings()]
