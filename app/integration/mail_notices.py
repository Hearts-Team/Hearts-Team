"""새 메일로 사용자에게 알린 내용을 30일 동안 보관한다. 메일 본문은 저장하지 않는다."""

import hashlib
import hmac
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from app.contracts import Scope

from .connections import (
    GMAIL,
    Connection,
    ConnectionStore,
    TokenUnreadable,
    connections,
    mail_notices,
)

KEEP_FOR = timedelta(days=30)
# 암호화할 때 붙이는 용도. 토큰의 암호문과 서로 바꿔 쓸 수 없다.
PURPOSE = "mail_notice"
# KMS는 한 번에 4,096바이트까지 암호화한다. 문구, 제목, 보낸 사람의 최대 바이트 수.
_LIMITS = (2400, 800, 800)
_SEPARATOR = "\x1f"


@dataclass(frozen=True)
class SavedNotice:
    notice_id: UUID
    received_at: datetime
    message: str = field(repr=False)
    subject: str = field(repr=False)
    sender: str = field(repr=False)


def _fit(text: str, limit: int) -> str:
    raw = text.replace(_SEPARATOR, " ").encode(errors="ignore")
    return raw[:limit].decode(errors="ignore")


def _owned(scope: Scope) -> sa.ColumnElement[bool]:
    return sa.and_(
        mail_notices.c.user_id == scope.user_id, mail_notices.c.assistant_id == scope.assistant_id
    )


class MailNotices:
    def __init__(
        self,
        store: ConnectionStore,
        hash_key: bytes,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._engine, self._cipher = store.engine, store.cipher
        self._hash_key = hash_key
        self._now = now

    def _sender_key(self, sender: str) -> str:
        address = (parseaddr(sender)[1] or sender).strip().lower()
        return hmac.new(
            self._hash_key, b"mail-notice-sender:" + address.encode(errors="ignore"), hashlib.sha256
        ).hexdigest()

    def add(
        self,
        scope: Scope,
        connection: Connection,
        notice: SavedNotice,
        queue: Callable[[sa.Connection], object],
        replaces: Collection[UUID] = (),
    ) -> bool:
        """새 알림 저장, 앞 알림 종료, 발송 요청을 한 번에 한다. 하나라도 실패하면 모두 되돌린다.

        메일을 읽은 뒤 연결을 끊거나 바꿨으면 아무것도 하지 않고 False를 돌려준다.
        """
        texts = (notice.message, notice.subject, notice.sender)
        content = _SEPARATOR.join(map(_fit, texts, _LIMITS))
        # KMS를 기다리는 동안 DB를 잠그지 않는다.
        encrypted = self._cipher.encrypt(scope, PURPOSE, content)
        with self._engine.begin() as conn:
            current = conn.scalar(
                sa.select(connections.c.encrypted_token)
                .where(
                    connections.c.user_id == scope.user_id,
                    connections.c.assistant_id == scope.assistant_id,
                    connections.c.service == GMAIL,
                )
                .with_for_update()
            )
            if current is None or bytes(current) != connection.encrypted_token:
                return False
            standing = sa.and_(
                _owned(scope),
                mail_notices.c.notice_id.in_(replaces),
                mail_notices.c.notice_id != notice.notice_id,
                mail_notices.c.replaced_by.is_(None),
            )
            matter = conn.scalar(
                sa.select(mail_notices.c.matter_id)
                .where(standing)
                .order_by(mail_notices.c.received_at)
                .limit(1)
            )
            insert = {"postgresql": postgresql.insert, "sqlite": sqlite.insert}[conn.dialect.name]
            added = conn.scalar(
                insert(mail_notices)
                .values(
                    notice_id=notice.notice_id,
                    user_id=scope.user_id,
                    assistant_id=scope.assistant_id,
                    matter_id=matter or notice.notice_id,
                    sender_key=self._sender_key(notice.sender),
                    encrypted_content=encrypted,
                    received_at=notice.received_at.astimezone(UTC),
                    expires_at=self._now() + KEEP_FOR,
                )
                .on_conflict_do_nothing()
                .returning(mail_notices.c.notice_id)
            )
            # Gmail이 같은 메일을 이력에 다시 적으면 이미 저장한 알림을 그대로 둔다.
            if added is not None:
                conn.execute(
                    mail_notices.update().where(standing).values(replaced_by=notice.notice_id)
                )
                queue(conn)
        return True

    def _rows(self, scope: Scope, *where):
        with self._engine.connect() as conn:
            return conn.execute(
                sa.select(mail_notices)
                .where(
                    _owned(scope),
                    mail_notices.c.replaced_by.is_(None),
                    mail_notices.c.expires_at > self._now(),
                    *where,
                )
                .order_by(mail_notices.c.received_at, mail_notices.c.notice_id)
            ).all()

    def _open(self, scope: Scope, row) -> SavedNotice | None:
        try:
            content = self._cipher.decrypt(scope, PURPOSE, bytes(row.encrypted_content))
        except TokenUnreadable:
            return None
        message, subject, sender = content.split(_SEPARATOR)
        at = row.received_at
        return SavedNotice(
            notice_id=row.notice_id,
            # SQLite는 시간대를 버린다.
            received_at=at if at.tzinfo else at.replace(tzinfo=UTC),
            message=message,
            subject=subject,
            sender=sender,
        )

    def valid(self, scope: Scope, notice_id: UUID) -> bool:
        """새 알림이 대신하거나, 30일이 지나거나, 연결을 끊었으면 거짓이다. 내용은 복호화하지 않는다."""
        return bool(self._rows(scope, mail_notices.c.notice_id == notice_id))

    def get(self, scope: Scope, notice_id: UUID) -> SavedNotice | None:
        for row in self._rows(scope, mail_notices.c.notice_id == notice_id):
            return self._open(scope, row)
        return None

    def from_sender(self, scope: Scope, sender: str) -> list[SavedNotice]:
        """같은 주소에서 온 메일로 알린 것 중 아직 유효한 알림. 오래된 것부터 준다."""
        rows = self._rows(scope, mail_notices.c.sender_key == self._sender_key(sender))
        return [saved for row in rows if (saved := self._open(scope, row))]

    def purge(self) -> int:
        with self._engine.begin() as conn:
            return conn.execute(
                mail_notices.delete().where(mail_notices.c.expires_at <= self._now())
            ).rowcount
