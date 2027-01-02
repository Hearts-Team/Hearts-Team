"""인증된 사용자의 원본 참조와 승인에 필요한 구간만 보관한다."""

from collections.abc import Collection
from datetime import datetime, timedelta
from random import uniform
from typing import get_args
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import AwareDatetime

from app.contracts import NotificationFacts, Scope, TimeWindow
from app.contracts._base import Contract
from app.contracts.proactivity import HoldReason

from .state import _same_deadline
from .store import (
    CLAIM_TIME,
    Device,
    ProposalRecord,
    Store,
    StoredProposal,
    StoredPush,
    _insert,
    _owned,
    _owner,
    _record,
    accepted_devices,
    device_claims,
    devices,
    proposals,
    pushes,
    receipts,
)

# 장애가 끝난 뒤에도 이보다 오래 기다리지 않는다.
_LONGEST_WAIT = timedelta(minutes=30)


def _wait(elapsed: timedelta, least: timedelta, after: timedelta | None) -> timedelta:
    """알림을 맡은 뒤 지난 시간만큼 더 기다려 간격을 두 배씩 늘린다.

    시도 횟수를 저장하지 않아도 되고 서버를 다시 켜도 간격이 처음으로 돌아가지 않는다.
    """
    wait = min(max(least, elapsed), _LONGEST_WAIT) if after is None else max(after, CLAIM_TIME)
    # 장애가 끝났을 때 여러 기기의 요청이 한꺼번에 몰리지 않게 한다.
    return wait * uniform(1, 1.25)


def _push_key(item: StoredPush):
    return _owner(item.scope) | {
        "kind": item.push.kind,
        "reference_id": item.push.reference_id,
        "result_version": item.result_version or 0,
    }


def _registered(scope: Scope, device: Device):
    return sa.and_(
        _owned(devices, scope),
        devices.c.device_id == device.device_id,
        devices.c.platform == device.platform,
        devices.c.push_token == device.push_token,
    )


class Periods(Contract, frozen=True):
    original: TimeWindow | None
    # 문의할 구간. 비어 있으면 문의처를 모르는 채 알림의 글만 읽은 접수다.
    windows: tuple[TimeWindow, ...]
    # 그 글에서 뽑은 업무명과 시각. 글 자체는 저장하지 않는다. 지킬 시각이 없었으면 비어 있다.
    facts: NotificationFacts | None = None
    # 예약이 없어져 다시 잡으라는 글로 시작했다. 연결한 일정의 버전을 적는 접수라 revision에 남기지 못한다.
    rebook: bool = False

    def saved(self) -> dict:
        return self.model_dump(mode="json", exclude_defaults=True)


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
            for table in (receipts, devices, accepted_devices, device_claims, proposals, pushes):
                conn.execute(sa.select(table).limit(0))
                if conn.dialect.name == "postgresql":
                    for privilege in ("INSERT", "UPDATE", "DELETE"):
                        if not conn.scalar(
                            sa.select(sa.func.has_table_privilege(table.name, privilege))
                        ):
                            raise sa.exc.SQLAlchemyError("예약 저장소 권한을 확인하세요.")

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
                        **_owner(owner), **values, periods=item.periods.saved()
                    )
                )
            return list(items)

    def known(self, owner: Scope) -> list[Receipt]:
        """이 사용자에게서 받아 아직 기한이 남은 접수 모두."""
        kept = _pending().where(_owned(receipts, owner), receipts.c.expires_at > self._now())
        with self._engine.connect() as conn:
            return [Receipt.read(row) for row in conn.execute(kept).mappings()]

    def keep(self, owner: Scope, item: Receipt, until: datetime) -> None:
        """그때까지 이 접수를 지우지 않는다. 이미 더 오래 남길 접수는 그대로 둔다."""
        with self._engine.begin() as conn:
            conn.execute(
                receipts.update()
                .where(
                    _owned(receipts, owner),
                    receipts.c.event_id == item.event_id,
                    receipts.c.expires_at < until,
                )
                .values(expires_at=until)
            )

    def prepare_offer(self, owner: Scope, item: Receipt, periods: Periods) -> bool:
        """최초 제안을 만들 때만 가능 시간을 고정한다. 재시작·중복 접수로 승인 조건을 바꾸지 않는다."""
        return self._revise(owner, item, periods=periods.saved())

    def renew(self, owner: Scope, item: Receipt, latest: Receipt) -> bool:
        """아직 제안하지 않은 접수를 지금 일정의 내용으로 바꾼다. 제안한 뒤에는 바꾸지 않는다."""
        return self._revise(
            owner,
            item,
            calendar_id=latest.calendar_id,
            revision=latest.revision,
            periods=latest.periods.saved(),
            expires_at=latest.expires_at,
        )

    def _revise(self, owner: Scope, item: Receipt, **values) -> bool:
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
                    .values(values)
                ).rowcount
                == 1
            )

    def due(self, edited: Collection[Scope] = ()) -> list[tuple[Scope, Receipt]]:
        """다시 볼 때가 된 접수. 그사이 일정을 고친 사용자(edited)의 접수는 때가 되지 않아도 돌려준다."""
        with self._engine.connect() as conn:
            now = self._now()
            ready = receipts.c.review_at <= now
            changed = sa.or_(sa.false(), *(_owned(receipts, owner) for owner in edited))
            waiting = (
                sa.select(receipts)
                .where(receipts.c.expires_at > now)
                .order_by(receipts.c.review_at, receipts.c.event_id)
            )
            # 고친 일정은 이번에만 표시되므로 때가 된 접수가 밀려 있어도 빠뜨리지 않는다.
            queries = waiting.where(ready).limit(100), waiting.where(~ready, changed)
            return [
                (Scope(user_id=r.user_id, assistant_id=r.assistant_id), Receipt.read(r))
                for query in queries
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

    def replace_deadline(self, owner: Scope, item: Receipt) -> None:
        """기한이 바뀐 일의 앞 마감은 다시 알리지 않는다. 같은 이름의 마감이 여럿이면 모두 남긴다.

        빌린 책마다 오는 반납 안내처럼 이름이 같은 다른 일일 수 있다. 틀린 알림 한 번이 놓치는 것보다 낫다.
        """

        def name(facts: NotificationFacts) -> str:
            return "".join(facts.subject.casefold().split())

        new = item.periods.facts
        # 이미 알린 마감도 센다. 알림을 보고 그 기한을 늘린 것일 수 있다.
        offered = (
            sa.select(proposals.c.proposal_id)
            .where(_owned(proposals, owner), proposals.c.event_id == receipts.c.event_id)
            .exists()
        )
        with self._turn(owner) as conn:
            known = _pending().where(
                _owned(receipts, owner),
                sa.or_(receipts.c.review_at.is_not(None), offered),
                receipts.c.event_id != item.event_id,
            )
            old = [
                (one.event_id, facts.deadline)
                for one in map(Receipt.read, conn.execute(known).mappings())
                if (facts := one.periods.facts)
                and facts.deadline
                and name(facts) == name(new)
                and not _same_deadline(facts.deadline, new.deadline)
            ]
            if old and all(_same_deadline(old[0][1], deadline) for _, deadline in old):
                conn.execute(
                    receipts.update()
                    .where(receipts.c.event_id.in_([number for number, _ in old]))
                    .values(review_at=None)
                )

    def unresolved(self, owner: Scope) -> list[StoredProposal]:
        """답할 수 있거나, 답할 기간은 지났어도 예약이 아직 시작하지 않아 다시 제안할 수 있는 것."""
        p, now = proposals.c, self._now()
        return self._proposals(
            owner, p.resolved_at.is_(None), sa.or_(p.expires_at > now, p.starts_at > now)
        )

    def link(self, owner: Scope, item: Receipt, event_id: UUID, revision: UUID) -> None:
        """글로 읽은 일이 본인 일정의 어느 것인지 적는다. 그 일정을 옮기면 제안을 내리기 위해서다."""
        with self._engine.begin() as conn:
            conn.execute(
                receipts.update()
                .where(_owned(receipts, owner), receipts.c.event_id == item.event_id)
                .values(calendar_id=event_id, revision=revision)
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
                p.source.label("proposal_source"),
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

    def taken(self, owner: Scope) -> list[ProposalRecord]:
        """예약 제안이 맡은 일. 다른 경로로 또 제안하지 않게 할 때 읽는다.

        답하지 않은 채 기간만 지난 제안은 뺀다. 아직 돕지 못한 일이라 다시 제안할 수 있다.
        """
        p = proposals.c
        answered = sa.or_(p.hold.in_(get_args(HoldReason)), p.resolved_at.is_not(None))
        query = sa.select(proposals).where(
            _owned(proposals, owner), sa.or_(p.expires_at > self._now(), answered)
        )
        with self._engine.connect() as conn:
            return [_record(row) for row in conn.execute(query).mappings()]

    def claim(self, item: StoredPush, device: Device) -> tuple[UUID, datetime] | None:
        """전송 직전의 등록과 접수 상태를 확인한다. 전송 중에는 DB 잠금을 잡지 않는다."""
        with self._turn(item.scope) as conn:
            now = self._now()
            if item.push.expires_at <= now:
                return None
            push_key = _push_key(item)
            key = push_key | {"device_id": device.device_id}
            accepted = sa.select(accepted_devices.c.device_id).filter_by(**key).exists()
            pending = sa.select(pushes.c.reference_id).filter_by(**push_key, sent_at=None).exists()
            ready = sa.select(devices.c.device_id).where(
                _registered(item.scope, device), pending, ~accepted
            )
            if conn.scalar(ready) is None:
                return None
            attempt, retry_at = uuid4(), min(now + CLAIM_TIME, item.push.expires_at)
            # 만료된 시도만 교체한다. 두 워커가 같은 기기로 동시에 전송할 수 없다.
            taken = conn.scalar(
                _insert(conn, device_claims)
                .values(**key, attempt=attempt, retry_at=retry_at)
                .on_conflict_do_update(
                    index_elements=list(device_claims.primary_key),
                    set_={"attempt": attempt, "retry_at": retry_at},
                    where=device_claims.c.retry_at <= now,
                )
                .returning(device_claims.c.attempt)
            )
            return (attempt, retry_at) if taken else None

    def finish_delivery(
        self,
        item: StoredPush,
        device: Device,
        attempt: UUID,
        outcome: str,
        *,
        least: timedelta = CLAIM_TIME,
        after: timedelta | None = None,
    ) -> None:
        """접수와 시도 해제를 같이 확정한다. 뒤늦은 응답은 다음 시도를 건드리지 않는다."""
        with self._turn(item.scope) as conn:
            current = sa.select(devices.c.device_id).where(_registered(item.scope, device))
            # 보내는 동안 토큰이 바뀌었으면 미루지 않고 아래에서 맡은 표시를 지운다.
            if outcome in ("retry", "rejected") and conn.scalar(current) is not None:
                # 맡은 표시를 다음 시도까지 남긴다. 거절된 알림은 만료될 때까지 다시 맡지 못한다.
                retry_at = item.push.expires_at
                if outcome == "retry":
                    now = self._now()
                    accepted_at = conn.scalar(
                        sa.select(pushes.c.accepted_at).filter_by(**_push_key(item))
                    )
                    # 전송처가 정한 대기가 아무리 길어도 만료까지만 더한다. 먼 날짜를 더하면 오류가 난다.
                    wait = min(_wait(now - accepted_at, least, after), retry_at - now)
                    retry_at = now + wait
                conn.execute(
                    device_claims.update()
                    .where(device_claims.c.attempt == attempt)
                    .values(retry_at=retry_at)
                )
                return
            claimed = (
                conn.execute(
                    device_claims.delete()
                    .where(device_claims.c.attempt == attempt)
                    .returning(*device_claims.primary_key)
                )
                .mappings()
                .one_or_none()
            )
            if claimed is None or item.push.expires_at <= self._now():
                return
            if outcome == "accepted":
                conn.execute(
                    _insert(conn, accepted_devices)
                    .values(**claimed, expires_at=item.push.expires_at)
                    .on_conflict_do_nothing()
                )
            elif outcome == "invalid":
                # 새로 등록한 토큰은 이전 토큰의 영구 거절로 지우지 않는다.
                conn.execute(
                    devices.update().where(_registered(item.scope, device)).values(push_token=None)
                )

    def mark_delivered(self, item: StoredPush, platform: str | None = None) -> None:
        """전송 도중 추가된 기기까지 모두 접수한 경우에만 대기열에서 뺀다.

        platform을 주면 그 플랫폼의 기기만 기다린다.
        """
        key = _push_key(item)
        registered = sa.select(devices.c.device_id).where(
            _owned(devices, item.scope), devices.c.push_token.is_not(None)
        )
        if platform is not None:
            registered = registered.where(devices.c.platform == platform)
        accepted = sa.select(accepted_devices.c.device_id).filter_by(**key)
        missing = registered.where(devices.c.device_id.not_in(accepted))
        with self._turn(item.scope) as conn:
            now = self._now()
            conn.execute(
                pushes.update()
                .filter_by(**key, sent_at=None)
                .where(pushes.c.expires_at > now, registered.exists(), ~missing.exists())
                .values(sent_at=now)
            )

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
            conn.execute(device_claims.delete().where(device_claims.c.retry_at <= now))
            conn.execute(accepted_devices.delete().where(accepted_devices.c.expires_at <= now))
            conn.execute(pushes.delete().where(pushes.c.expires_at <= now - timedelta(hours=2)))
