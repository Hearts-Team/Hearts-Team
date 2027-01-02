"""개발자별 API 키의 해시와 사용 이력."""

import sqlalchemy as sa
from alembic import op

revision = "0001_developer_keys"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "developer_keys",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("owner", sa.String(128), nullable=False),
        sa.Column("digest", sa.String(64), unique=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_developer_keys_owner", "developer_keys", ["owner"])


def downgrade() -> None:
    op.drop_table("developer_keys")
