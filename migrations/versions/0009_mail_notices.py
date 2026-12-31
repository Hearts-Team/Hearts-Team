"""새 메일로 사용자에게 알린 내용. 문구, 제목, 보낸 사람은 암호문만 둔다."""

import sqlalchemy as sa
from alembic import op

revision = "0009_mail_notices"
down_revision = "0008_gmail_watch"


def upgrade() -> None:
    op.create_table(
        "proactivity_mail_notices",
        sa.Column("notice_id", sa.Uuid, primary_key=True),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("assistant_id", sa.Uuid, nullable=False),
        sa.Column("matter_id", sa.Uuid, nullable=False),
        sa.Column("sender_key", sa.String(64), nullable=False),
        sa.Column("encrypted_content", sa.LargeBinary, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("replaced_by", sa.Uuid),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Index("ix_mail_notices_sender", "user_id", "assistant_id", "sender_key"),
        sa.Index("ix_mail_notices_expiry", "expires_at"),
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DO $$
            BEGIN
                IF current_schema() = 'public' AND EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = 'hearts_runtime'
                ) THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON
                        public.proactivity_mail_notices TO hearts_runtime;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    op.drop_table("proactivity_mail_notices")
