"""예약 문의 알림의 재전송 확인과 기기별 푸시 접수."""

import sqlalchemy as sa
from alembic import op

revision = "0004_booking_delivery"
down_revision = "0003_proactivity_problems"


def upgrade() -> None:
    with op.batch_alter_table("proactivity_devices") as table:
        table.alter_column("push_token", existing_type=sa.Text, nullable=True)
    op.create_table(
        "proactivity_receipts",
        sa.Column("event_id", sa.Uuid, primary_key=True),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("assistant_id", sa.Uuid, nullable=False),
        sa.Column("notification_id", sa.Uuid, nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("calendar_id", sa.Uuid, nullable=False),
        sa.Column("revision", sa.Uuid, nullable=False),
        sa.Column("periods", sa.JSON, nullable=False),
        sa.Column("review_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Index("ix_receipts_notification", "user_id", "assistant_id", "notification_id"),
        sa.Index("ix_receipts_review", "review_at"),
        sa.Index("ix_receipts_expiry", "expires_at"),
    )
    op.create_table(
        "proactivity_device_acceptance",
        sa.Column("user_id", sa.Uuid, primary_key=True),
        sa.Column("assistant_id", sa.Uuid, primary_key=True),
        sa.Column("device_id", sa.Uuid, primary_key=True),
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("reference_id", sa.Uuid, primary_key=True),
        sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    if op.get_context().dialect.name == "postgresql":
        # 일반 API 계정은 키·마이그레이션 권한을 받지 않는다.
        op.execute("""
            DO $$
            BEGIN
                IF current_schema() = 'public' AND EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = 'hearts_runtime'
                ) THEN
                    GRANT USAGE ON SCHEMA public TO hearts_runtime;
                    GRANT SELECT, INSERT, UPDATE, DELETE ON
                        public.proactivity_devices, public.proactivity_proposals,
                        public.proactivity_pushes, public.proactivity_receipts,
                        public.proactivity_device_acceptance TO hearts_runtime;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    op.drop_table("proactivity_device_acceptance")
    op.drop_table("proactivity_receipts")
    # 이전 규격에는 푸시 미동의 기기를 표현할 수 없다.
    op.execute("DELETE FROM proactivity_devices WHERE push_token IS NULL")
    with op.batch_alter_table("proactivity_devices") as table:
        table.alter_column("push_token", existing_type=sa.Text, nullable=False)
