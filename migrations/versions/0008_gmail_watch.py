"""새 메일 신호를 연결과 잇는 값과 마지막으로 읽은 위치."""

import sqlalchemy as sa
from alembic import op

revision = "0008_gmail_watch"
down_revision = "0007_social_key_erasure"


def upgrade() -> None:
    # 이미 연결한 행은 비워 두고, 서버가 신호를 신청할 때 채운다.
    op.add_column("oauth_connections", sa.Column("account_key", sa.String(64)))
    op.add_column("oauth_connections", sa.Column("cursor", sa.String(32)))
    op.create_index("ix_oauth_connections_account_key", "oauth_connections", ["account_key"])


def downgrade() -> None:
    op.drop_index("ix_oauth_connections_account_key", "oauth_connections")
    op.drop_column("oauth_connections", "cursor")
    op.drop_column("oauth_connections", "account_key")
