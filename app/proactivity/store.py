"""제안, 기기, 보낼 알림을 저장하고 찾고 바꾼다.

알릴지 판단하는 일과 푸시를 보내는 일은 하지 않는다. 표의 소유자는 사용자와 비서다. 연결 계정은
제안을 만들 때와 앱이 조회할 때 다를 수 있어 소유자로 쓰지 않는다.

푸시 토큰과 제안 문장이 오류 로그에 남지 않도록 엔진은 hide_parameters=True로 만든다.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from app.contracts import DeviceRegistration, Proposal, PushNotification, Scope
from app.contracts.proactivity import ConflictRef

from .columns import UtcDateTime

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
    sa.Column("push_token", sa.Text, nullable=False),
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


@dataclass(frozen=True)
class Device:
    device_id: UUID
    platform: str
    push_token: str = field(repr=False)


@dataclass(frozen=True)
class StoredProposal:
    proposal: Proposal
    event_id: UUID
    conflict: ConflictRef | None
    deadline: datetime | None
    resolved_at: datetime | None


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


class Store:
    """오류 없이 끝난 저장은 서버가 꺼져도 남는다. 오류가 나면 그 호출은 아무것도 저장하지 않는다."""

    def __init__(self, engine: sa.Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._engine = engine
        self._now = now

    def register_device(
        self, scope: Scope, device_id: UUID, registration: DeviceRegistration
    ) -> None:
        """이미 있는 기기면 최신 정보로 바꾼다.

        주인도 함께 바꾼다. 토큰만 바꾸면 같은 휴대폰에 새로 로그인한 사람이 이전 사람의 알림을 받는다.
        """
        values = _owner(scope) | {
            "platform": registration.platform,
            "push_token": registration.push_token,
        }
        with self._engine.begin() as conn:
            conn.execute(
                _insert(conn, devices)
                .values(device_id=device_id, **values)
                .on_conflict_do_update(index_elements=[devices.c.device_id], set_=values)
            )

    def unregister_device(self, scope: Scope, device_id: UUID) -> bool:
        """토큰까지 지운다. 본인의 기기가 아니거나 이미 없으면 False를 돌려준다."""
        mine = sa.and_(_owned(devices, scope), devices.c.device_id == device_id)
        with self._engine.begin() as conn:
            return conn.execute(devices.delete().where(mine)).rowcount == 1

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
        row = _owner(scope) | proposal.model_dump() | {"event_id": event_id, "deadline": deadline}
        if conflict:
            row |= {f"conflict_{name}": value for name, value in conflict.model_dump().items()}
        push = PushNotification(
            kind="proposal", reference_id=proposal.proposal_id, expires_at=proposal.expires_at
        )
        with self._engine.begin() as conn:
            conn.execute(proposals.insert().values(row))
            conn.execute(pushes.insert().values(self._push_row(scope, push, None)))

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
        """처음 해결됐을 때만 시각을 남긴다. 바꾼 것이 없으면 False를 돌려준다."""
        change = proposals.update().where(
            _owned(proposals, scope),
            proposals.c.proposal_id == proposal_id,
            proposals.c.resolved_at.is_(None),
        )
        with self._engine.begin() as conn:
            return conn.execute(change.values(resolved_at=self._now())).rowcount == 1

    def add_push(
        self, scope: Scope, push: PushNotification, *, result_version: int | None = None
    ) -> bool:
        """보낼 알림을 저장한다. 같은 알림이 이미 있으면 그대로 두고 False를 돌려준다."""
        if (push.kind == "result") != (result_version is not None):
            raise ValueError("결과 알림에만 버전이 필요합니다.")
        if result_version is not None and result_version < 1:
            raise ValueError("결과 버전은 1부터입니다.")
        with self._engine.begin() as conn:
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
