"""사용자가 연결한 외부 계정의 암호화한 갱신 토큰."""

import sqlalchemy as sa
from alembic import op

revision = "0006_oauth_connections"
down_revision = "0005_device_claims"


def upgrade() -> None:
    op.create_table(
        "oauth_connections",
        sa.Column("user_id", sa.Uuid, primary_key=True),
        sa.Column("assistant_id", sa.Uuid, primary_key=True),
        sa.Column("service", sa.String(32), primary_key=True),
        sa.Column("encrypted_token", sa.LargeBinary, nullable=False),
        sa.Column("client_id", sa.String(255), nullable=False),
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DO $$
            BEGIN
                IF current_schema() = 'public' AND EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = 'hearts_runtime'
                ) THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON
                        public.oauth_connections TO hearts_runtime;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    op.drop_table("oauth_connections")
