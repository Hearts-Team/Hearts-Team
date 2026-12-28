"""인증된 사용자의 원본 참조와 승인에 필요한 구간만 보관한다."""

from datetime import datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from pydantic import AwareDatetime

from app.contracts import Scope, TimeWindow
from app.contracts._base import Contract

from .store import Store, _owned, _owner, accepted_devices, devices, proposals, pushes, receipts


class Periods(Contract, frozen=True):
    original: TimeWindow | None
    windows: tuple[TimeWindow, ...]


class Receipt(Contract, frozen=True):
    event_id: UUID
    notification_id: UUID
    digest: str
    occurred_at: AwareDatetime
    calendar_id: UUID
    revision: UUID
    periods: Periods
    review_at: AwareDatetime | None
    expires_at: AwareDatetime

    @classmethod
    def read(cls, row) -> "Receipt":
        return cls.model_validate({name: row[name] for name in cls.model_fields})


def _pending():
    return sa.select(receipts).order_by(receipts.c.event_id)


class BookingStore(Store):
    def check_setup(self) -> None:
        with self._engine.connect() as conn:
            for table in (receipts, devices, accepted_devices, proposals, pushes):
                conn.execute(sa.select(table).limit(0))
                if conn.dialect.name == "postgresql":
                    for privilege in ("INSERT", "UPDATE", "DELETE"):
                        if not conn.scalar(
                            sa.select(sa.func.has_table_privilege(table.name, privilege))
                        ):
                            raise sa.exc.SQLAlchemyError("예약 저장소 권한을 확인하세요.")

    def registered(self, owner: Scope, device_id: UUID) -> bool:
        with self._engine.connect() as conn:
            return (
                conn.scalar(
                    sa.select(devices.c.device_id).where(
                        _owned(devices, owner), devices.c.device_id == device_id
                    )
                )
                is not None
            )

    def receive(
        self, owner: Scope, notification_id: UUID, items: tuple[Receipt, ...] = ()
    ) -> list[Receipt]:
        # 하나의 알림에 여러 항목이 있어도 전부 접수하거나 전부 되돌린다.
        with self._turn(owner) as conn:
            rows = (
                conn.execute(
                    _pending().where(
                        _owned(receipts, owner), receipts.c.notification_id == notification_id
                    )
                )
                .mappings()
                .all()
            )
            if rows or not items:
                return [Receipt.read(row) for row in rows]
            for item in items:
                values = item.model_dump(exclude={"periods"})
                conn.execute(
                    receipts.insert().values(
                        **_owner(owner), **values, periods=item.periods.model_dump(mode="json")
                    )
                )
            return list(items)

    def prepare_offer(self, owner: Scope, item: Receipt, periods: Periods) -> bool:
        """최초 제안을 만들 때만 가능 시간을 고정한다. 재시작·중복 접수로 승인 조건을 바꾸지 않는다."""
        with self._turn(owner) as conn:
            offered = (
                sa.select(proposals.c.proposal_id)
                .where(_owned(proposals, owner), proposals.c.event_id == item.event_id)
                .exists()
            )
            return (
                conn.execute(
                    receipts.update()
                    .where(
                        _owned(receipts, owner),
                        receipts.c.event_id == item.event_id,
                        receipts.c.review_at == item.review_at,
                        ~offered,
                    )
                    .values(periods=periods.model_dump(mode="json"))
                ).rowcount
                == 1
            )

    def due(self) -> list[tuple[Scope, Receipt]]:
        with self._engine.connect() as conn:
            now = self._now()
            query = (
                sa.select(receipts)
                .where(receipts.c.review_at <= now, receipts.c.expires_at > now)
                .order_by(receipts.c.review_at, receipts.c.event_id)
                .limit(100)
            )
            return [
                (Scope(user_id=r.user_id, assistant_id=r.assistant_id), Receipt.read(r))
                for r in conn.execute(query).mappings()
            ]

    def reviewed(self, owner: Scope, item: Receipt, next_time: datetime | None) -> None:
        with self._engine.begin() as conn:
            conn.execute(
                receipts.update()
                .where(
                    _owned(receipts, owner),
                    receipts.c.event_id == item.event_id,
                    receipts.c.review_at == item.review_at,
                )
                .values(review_at=next_time)
            )

    def sources(
        self, owner: Scope, events: tuple[UUID, ...] = (), *, proposal_id: UUID | None = None
    ):
        if not events and proposal_id is None:
            return []
        r, p = receipts.c, proposals.c
        joined = receipts.join(
            proposals,
            sa.and_(
                r.user_id == p.user_id, r.assistant_id == p.assistant_id, r.event_id == p.event_id
            ),
        )
        query = (
            sa.select(
                receipts,
                p.proposal_id,
                p.expires_at.label("proposal_expires"),
                p.conflict_event_id,
                p.conflict_revision,
                p.resolved_at,
            )
            .select_from(joined)
            .where(_owned(receipts, owner), r.expires_at > self._now())
        )
        if proposal_id is not None:
            query = query.where(p.proposal_id == proposal_id)
        if events:
            query = query.where(r.event_id.in_(events))
        with self._engine.connect() as conn:
            return conn.execute(query.order_by(p.proposal_id)).mappings().all()

    def cleanup(self) -> None:
        now = self._now()
        with self._engine.begin() as conn:
            # 접근 가능한 통화 결과와 같은 문제의 이력이 남아 있는 동안에는 지우지 않는다.
            old = (
                sa.select(receipts.c.event_id)
                .where(
                    receipts.c.expires_at <= now,
                    receipts.c.user_id == proposals.c.user_id,
                    receipts.c.assistant_id == proposals.c.assistant_id,
                    receipts.c.event_id == proposals.c.event_id,
                )
                .exists()
            )
            conn.execute(proposals.delete().where(old, proposals.c.reference_until <= now))
            conn.execute(receipts.delete().where(receipts.c.expires_at <= now))
            conn.execute(accepted_devices.delete().where(accepted_devices.c.expires_at <= now))
            conn.execute(pushes.delete().where(pushes.c.expires_at <= now - timedelta(hours=2)))
