"""기기별 푸시를 맡은 시도와 재시도 가능한 시각을 보관한다."""

import sqlalchemy as sa
from alembic import op

revision = "0005_device_claims"
down_revision = "0004_booking_delivery"


def upgrade() -> None:
    op.create_table(
        "proactivity_device_claims",
        sa.Column("user_id", sa.Uuid, primary_key=True),
        sa.Column("assistant_id", sa.Uuid, primary_key=True),
        sa.Column("device_id", sa.Uuid, primary_key=True),
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("reference_id", sa.Uuid, primary_key=True),
        sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("attempt", sa.Uuid, nullable=False, unique=True),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Index("ix_device_claims_retry", "retry_at"),
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DO $$
            BEGIN
                IF current_schema() = 'public' AND EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = 'hearts_runtime'
                ) THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON
                        public.proactivity_device_claims TO hearts_runtime;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    op.drop_table("proactivity_device_claims")
