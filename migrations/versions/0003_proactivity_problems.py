"""제안의 원인 소식, 같은 일을 묶는 번호, 재안내 보류."""

import sqlalchemy as sa
from alembic import op

revision = "0003_proactivity_problems"
down_revision = "0002_proactivity_store"

TABLE = "proactivity_proposals"
EVENT_INDEX = "ux_proactivity_proposals_event"


def upgrade() -> None:
    for column in (
        sa.Column("problem_id", sa.Uuid),
        sa.Column("problem_started_at", sa.DateTime(timezone=True)),
        sa.Column("source", sa.JSON),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("reoffer_until", sa.DateTime(timezone=True)),
        sa.Column("reference_until", sa.DateTime(timezone=True)),
        sa.Column("hold", sa.Text),
    ):
        op.add_column(TABLE, column)
    # 이미 있는 제안은 저마다 다른 일로 본다.
    op.execute(f"UPDATE {TABLE} SET problem_id = proposal_id")
    with op.batch_alter_table(TABLE) as table:
        table.alter_column("problem_id", existing_type=sa.Uuid, nullable=False)
    op.create_index(EVENT_INDEX, TABLE, ["user_id", "assistant_id", "event_id"], unique=True)


def downgrade() -> None:
    op.drop_index(EVENT_INDEX, TABLE)
    with op.batch_alter_table(TABLE) as table:
        for name in (
            "hold",
            "reference_until",
            "reoffer_until",
            "starts_at",
            "source",
            "problem_started_at",
            "problem_id",
        ):
            table.drop_column(name)
