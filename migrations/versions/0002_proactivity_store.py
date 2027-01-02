"""제안, 기기, 보낼 알림."""

import sqlalchemy as sa
from alembic import op

revision = "0002_proactivity_store"
down_revision = "0001_developer_keys"


def upgrade() -> None:
    op.create_table(
        "proactivity_devices",
        sa.Column("device_id", sa.Uuid, primary_key=True),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("assistant_id", sa.Uuid, nullable=False),
        sa.Column("platform", sa.Text, nullable=False),
        sa.Column("push_token", sa.Text, nullable=False),
    )
    op.create_table(
        "proactivity_proposals",
        sa.Column("proposal_id", sa.Uuid, primary_key=True),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("assistant_id", sa.Uuid, nullable=False),
        sa.Column("event_id", sa.Uuid, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("conflict_account_id", sa.Uuid),
        sa.Column("conflict_event_id", sa.Text),
        sa.Column("conflict_revision", sa.Text),
        sa.Column("deadline", sa.DateTime(timezone=True)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "proactivity_pushes",
        sa.Column("user_id", sa.Uuid, primary_key=True),
        sa.Column("assistant_id", sa.Uuid, primary_key=True),
        sa.Column("kind", sa.Text, primary_key=True),
        sa.Column("reference_id", sa.Uuid, primary_key=True),
        sa.Column("result_version", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("proactivity_pushes")
    op.drop_table("proactivity_proposals")
    op.drop_table("proactivity_devices")
