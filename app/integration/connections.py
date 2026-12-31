"""사용자가 연결한 외부 계정의 갱신 토큰을 암호화해 보관한다.

암호화와 복호화는 AWS KMS가 한다. 열쇠는 KMS 밖으로 나오지 않고 DB에는 암호문만 남는다.
비밀값은 로그와 예외 메시지에 넣지 않는다.
"""

from dataclasses import dataclass, field

import boto3
import sqlalchemy as sa
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.dialects import postgresql, sqlite

from app.contracts import Scope

GMAIL = "gmail"
REGION = "ap-northeast-2"

# 표를 바꾸면 migrations/에 리비전을 추가한다.
metadata = sa.MetaData()
connections = sa.Table(
    "oauth_connections",
    metadata,
    sa.Column("user_id", sa.Uuid, primary_key=True),
    sa.Column("assistant_id", sa.Uuid, primary_key=True),
    sa.Column("service", sa.String(32), primary_key=True),
    sa.Column("encrypted_token", sa.LargeBinary, nullable=False),
    # 토큰을 발급받은 앱. 갱신할 때 같은 클라이언트를 써야 한다.
    sa.Column("client_id", sa.String(255), nullable=False),
    # 새 메일 신호의 계정을 찾는 값(메일 주소의 HMAC)과 마지막으로 읽은 위치. 신호를 신청할 때 채운다.
    sa.Column("account_key", sa.String(64), index=True),
    sa.Column("cursor", sa.String(32)),
)
# 새 메일로 사용자에게 알린 내용. 연결과 함께 지워야 해서 여기에 둔다. 읽고 쓰는 곳은 mail_notices.py다.
# 이름이 proactivity_로 시작하는 표의 데이터는 백업하지 않는다.
mail_notices = sa.Table(
    "proactivity_mail_notices",
    metadata,
    sa.Column("notice_id", sa.Uuid, primary_key=True),
    sa.Column("user_id", sa.Uuid, nullable=False),
    sa.Column("assistant_id", sa.Uuid, nullable=False),
    # 어떤 일인가. 앞 알림을 대신하면 그 알림의 값을 이어받는다.
    sa.Column("matter_id", sa.Uuid, nullable=False),
    # 보낸 주소의 HMAC. 같은 주소에서 온 앞 알림을 찾는 데만 쓴다.
    sa.Column("sender_key", sa.String(64), nullable=False),
    sa.Column("encrypted_content", sa.LargeBinary, nullable=False),
    sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    # 이 알림을 대신한 새 알림. 비어 있으면 아직 유효하다.
    sa.Column("replaced_by", sa.Uuid),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Index("ix_mail_notices_sender", "user_id", "assistant_id", "sender_key"),
    sa.Index("ix_mail_notices_expiry", "expires_at"),
)


class TokenUnavailable(Exception):
    """KMS를 지금 쓸 수 없다. 저장된 연결은 그대로이므로 나중에 다시 시도한다."""


class TokenUnreadable(Exception):
    """암호문이 이 사용자의 것이 아니거나 손상됐다. 다시 연결해야 한다."""


@dataclass(frozen=True)
class Connection:
    client_id: str
    encrypted_token: bytes = field(repr=False)
    cursor: str | None = None


def kms_client():
    # 장애 때 호출이 반복돼 비용과 대기가 늘지 않도록 한 번만 다시 시도한다.
    return boto3.client(
        "kms",
        region_name=REGION,
        config=Config(connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 2}),
    )


class TokenCipher:
    """KMS 열쇠 하나로 모든 사용자의 토큰을 암호화한다."""

    def __init__(self, kms, key_id: str):
        self._kms = kms
        self._key_id = key_id

    @staticmethod
    def _context(scope: Scope, service: str) -> dict[str, str]:
        # 복호화할 때 같은 값이 아니면 KMS가 거절한다. 다른 사용자의 행으로 옮긴 암호문은 열리지 않는다.
        # CloudTrail에 그대로 남으므로 가명 ID와 서비스 이름만 넣는다.
        return {
            "user_id": str(scope.user_id),
            "assistant_id": str(scope.assistant_id),
            "service": service,
        }

    def encrypt(self, scope: Scope, service: str, token: str) -> bytes:
        try:
            return self._kms.encrypt(
                KeyId=self._key_id,
                Plaintext=token.encode(),
                EncryptionContext=self._context(scope, service),
            )["CiphertextBlob"]
        except (BotoCoreError, ClientError):
            raise TokenUnavailable("토큰을 암호화하지 못했습니다.") from None

    def decrypt(self, scope: Scope, service: str, encrypted: bytes) -> str:
        try:
            return self._kms.decrypt(
                KeyId=self._key_id,
                CiphertextBlob=encrypted,
                EncryptionContext=self._context(scope, service),
            )["Plaintext"].decode()
        except ClientError as error:
            if error.response["Error"]["Code"] == "InvalidCiphertextException":
                raise TokenUnreadable("저장된 토큰을 읽을 수 없습니다.") from None
            raise TokenUnavailable("토큰을 복호화하지 못했습니다.") from None
        except BotoCoreError:
            raise TokenUnavailable("토큰을 복호화하지 못했습니다.") from None


class ConnectionStore:
    """사용자와 비서마다 서비스별 연결을 하나씩 둔다. 이 표를 읽고 쓰는 곳은 여기뿐이다."""

    def __init__(self, engine: sa.Engine, cipher: TokenCipher):
        self.engine = engine
        self.cipher = cipher

    @staticmethod
    def _owned(scope: Scope, service: str):
        return sa.and_(
            connections.c.user_id == scope.user_id,
            connections.c.assistant_id == scope.assistant_id,
            connections.c.service == service,
        )

    def check_setup(self) -> None:
        with self.engine.connect() as conn:
            for table in (connections, mail_notices):
                conn.execute(sa.select(table).limit(0))
                if conn.dialect.name != "postgresql":
                    continue
                for privilege in ("INSERT", "UPDATE", "DELETE"):
                    if not conn.scalar(
                        sa.select(sa.func.has_table_privilege(table.name, privilege))
                    ):
                        raise sa.exc.SQLAlchemyError("연결 저장소 권한을 확인하세요.")

    @staticmethod
    def _forget_notices(conn: sa.Connection, scope: Scope, service: str) -> None:
        # 연결 행을 바꾼 뒤에 지운다. 그 행을 잠그고 알림을 저장하던 중이었다면 끝난 뒤에 지우게 된다.
        if service == GMAIL:
            conn.execute(
                mail_notices.delete().where(
                    mail_notices.c.user_id == scope.user_id,
                    mail_notices.c.assistant_id == scope.assistant_id,
                )
            )

    def save(self, scope: Scope, service: str, client_id: str, refresh_token: str) -> None:
        """이미 연결돼 있으면 새 토큰으로 바꾼다. 암호화에 실패하면 이전 연결을 그대로 둔다."""
        values = {
            "encrypted_token": self.cipher.encrypt(scope, service, refresh_token),
            "client_id": client_id,
            # 다른 계정으로 바꿨을 수 있으므로 처음부터 다시 정한다.
            "account_key": None,
            "cursor": None,
        }
        dialect = postgresql if self.engine.dialect.name == "postgresql" else sqlite
        with self.engine.begin() as conn:
            conn.execute(
                dialect.insert(connections)
                .values(
                    user_id=scope.user_id,
                    assistant_id=scope.assistant_id,
                    service=service,
                    **values,
                )
                .on_conflict_do_update(index_elements=list(connections.primary_key), set_=values)
            )
            self._forget_notices(conn, scope, service)

    def load(self, scope: Scope, service: str) -> Connection | None:
        """연결하지 않았으면 None을 돌려준다. 토큰은 refresh_token을 부를 때만 복호화한다."""
        with self.engine.connect() as conn:
            row = conn.execute(
                sa.select(connections).where(self._owned(scope, service))
            ).one_or_none()
        return None if row is None else self._connection(row)

    @staticmethod
    def _connection(row) -> Connection:
        return Connection(row.client_id, bytes(row.encrypted_token), row.cursor)

    def _all(self, *where) -> list[tuple[Scope, Connection]]:
        with self.engine.connect() as conn:
            rows = conn.execute(sa.select(connections).where(*where)).all()
        return [
            (Scope(user_id=row.user_id, assistant_id=row.assistant_id), self._connection(row))
            for row in rows
        ]

    def connected(self, service: str) -> list[tuple[Scope, Connection]]:
        return self._all(connections.c.service == service)

    def find(self, service: str, account_key: str) -> list[tuple[Scope, Connection]]:
        """같은 외부 계정을 연결한 사용자. 여러 명이 한 계정을 연결할 수 있다."""
        return self._all(connections.c.service == service, connections.c.account_key == account_key)

    def _update(self, scope: Scope, service: str, connection: Connection, **values) -> bool:
        """그 사이 연결을 끊거나 바꿨으면 아무것도 바꾸지 않고 False를 돌려준다."""
        with self.engine.begin() as conn:
            return bool(
                conn.execute(
                    connections.update()
                    .where(
                        self._owned(scope, service),
                        connections.c.encrypted_token == connection.encrypted_token,
                    )
                    .values(**values)
                ).rowcount
            )

    def set_account(
        self, scope: Scope, service: str, connection: Connection, account_key: str, cursor: str
    ) -> bool:
        """신호의 계정과 연결을 잇는다. 이미 읽던 위치가 있으면 그대로 둔다."""
        return self._update(
            scope,
            service,
            connection,
            account_key=account_key,
            cursor=sa.func.coalesce(connections.c.cursor, cursor),
        )

    def move_cursor(self, scope: Scope, service: str, connection: Connection, cursor: str) -> bool:
        return self._update(scope, service, connection, cursor=cursor)

    def refresh_token(self, scope: Scope, service: str, connection: Connection) -> str:
        return self.cipher.decrypt(scope, service, connection.encrypted_token)

    def delete(self, scope: Scope, service: str) -> bool:
        """토큰과 그 연결로 만든 알림을 지운다. KMS가 멈춰도 지울 수 있다. 연결이 없었으면 False."""
        with self.engine.begin() as conn:
            deleted = conn.execute(connections.delete().where(self._owned(scope, service)))
            self._forget_notices(conn, scope, service)
            return bool(deleted.rowcount)
