"""새 메일로 사용자에게 알린 내용을 30일 동안 보관한다. 메일 본문은 저장하지 않는다."""

import hashlib
import hmac
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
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
# 대화에서 한 번에 다시 보는 최대 건수(임시값). 한 건마다 KMS를 부른다.
RECENT = 20
# 암호화할 때 붙이는 용도. 토큰의 암호문과 서로 바꿔 쓸 수 없다.
PURPOSE = "mail_notice"
# KMS는 한 번에 4,096바이트까지 암호화한다. 문구, 제목, 보낸 사람의 최대 바이트 수.
_LIMITS = (2400, 800, 800)
_SEPARATOR = "\x1f"
# 암호화할 수 없어 내용을 저장하지 못했을 때 앞 알림 대신 보여 줄 문구.
CHECK_MAIL = "앞서 알려 드린 내용이 바뀌었어요. 메일을 직접 확인해 주세요."


@dataclass(frozen=True)
class SavedNotice:
    notice_id: UUID
    received_at: datetime
    message: str = field(repr=False)
    subject: str = field(repr=False)
    sender: str = field(repr=False)
    # 이 알림이 대신한 앞 알림 전부. 문구를 조회할 때만 채운다.
    replaces: tuple[UUID, ...] = ()


def address(sender: str) -> str:
    return parseaddr(sender)[1].strip().lower()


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
        value = b"mail-notice-sender:" + address(sender).encode(errors="ignore")
        return hmac.new(self._hash_key, value, hashlib.sha256).hexdigest()

    def add(
        self,
        scope: Scope,
        connection: Connection,
        notice: SavedNotice,
        queue: Callable[[sa.Connection], object],
        replaces: Collection[UUID] = (),
        *,
        sealed: bool = True,
    ) -> bool:
        """새 알림 저장, 앞 알림 종료, 발송 요청을 한 번에 한다. 하나라도 실패하면 모두 되돌린다.

        메일을 읽은 뒤 연결을 끊거나 바꿨으면 아무것도 하지 않고 False를 돌려준다.
        sealed가 거짓이면 KMS를 쓰지 않는다. 내용을 저장하지 않고 CHECK_MAIL로만 알린다.
        """
        texts = (notice.message, notice.subject, notice.sender)
        content = _SEPARATOR.join(map(_fit, texts, _LIMITS))
        # KMS를 기다리는 동안 DB를 잠그지 않는다.
        encrypted = self._cipher.encrypt(scope, PURPOSE, content) if sealed else b""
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
            matters = conn.scalars(
                sa.select(mail_notices.c.matter_id)
                .where(standing)
                .order_by(mail_notices.c.received_at)
            ).all()
            matter = matters[0] if matters else notice.notice_id
            insert = {"postgresql": postgresql.insert, "sqlite": sqlite.insert}[conn.dialect.name]
            added = conn.scalar(
                insert(mail_notices)
                .values(
                    notice_id=notice.notice_id,
                    user_id=scope.user_id,
                    assistant_id=scope.assistant_id,
                    matter_id=matter,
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
                conn.execute(
                    mail_notices.update()
                    .where(_owned(scope), mail_notices.c.matter_id.in_(matters))
                    .values(matter_id=matter)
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
        message, subject, sender = CHECK_MAIL, "", ""
        if encrypted := bytes(row.encrypted_content):
            try:
                content = self._cipher.decrypt(scope, PURPOSE, encrypted)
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
            if saved := self._open(scope, row):
                return replace(saved, replaces=self._replaced(scope, row.matter_id))
        return None

    def _replaced(self, scope: Scope, matter_id: UUID) -> tuple[UUID, ...]:
        # 앱이 중간 알림을 놓쳤어도 화면에 남은 것을 모두 지우도록, 같은 일의 앞 알림을 모두 준다.
        with self._engine.connect() as conn:
            return tuple(
                conn.scalars(
                    sa.select(mail_notices.c.notice_id)
                    .where(
                        _owned(scope),
                        mail_notices.c.matter_id == matter_id,
                        mail_notices.c.replaced_by.is_not(None),
                    )
                    .order_by(mail_notices.c.received_at, mail_notices.c.notice_id)
                )
            )

    def from_sender(self, scope: Scope, sender: str) -> list[SavedNotice]:
        """같은 주소에서 온 메일로 알린 것 중 아직 유효한 알림. 오래된 것부터 준다."""
        if not address(sender):
            return []
        rows = self._rows(scope, mail_notices.c.sender_key == self._sender_key(sender))
        return [saved for row in rows if (saved := self._open(scope, row))]

    def recent(self, scope: Scope) -> tuple[list[SavedNotice], int]:
        """아직 유효한 알림을 최신순으로 주고, 많아서 뺀 건수를 함께 준다."""
        rows = self._rows(scope)[::-1]
        kept = [saved for row in rows[:RECENT] if (saved := self._open(scope, row))]
        return kept, len(rows[RECENT:])

    def purge(self) -> int:
        with self._engine.begin() as conn:
            return conn.execute(
                mail_notices.delete().where(mail_notices.c.expires_at <= self._now())
            ).rowcount
