"""queue fairness indexes, endpoint throttled_until, and delivery total_attempts

Revision ID: 0007
Revises: 0006
Create Date: 2027-01-01 13:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_BATCH = sa.text(
    """
    WITH target AS (
        SELECT d.id
        FROM deliveries d
        WHERE d.total_attempts = 0
          AND EXISTS (SELECT 1 FROM attempts a WHERE a.delivery_id = d.id)
        LIMIT 5000
    ),
    counts AS (
        SELECT a.delivery_id, count(*) AS cnt
        FROM attempts a
        JOIN target t ON t.id = a.delivery_id
        GROUP BY a.delivery_id
    )
    UPDATE deliveries d
    SET total_attempts = counts.cnt
    FROM counts
    WHERE d.id = counts.delivery_id
    """
)


def upgrade() -> None:
    op.add_column(
        "endpoints",
        sa.Column("throttled_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "deliveries",
        sa.Column("total_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_deliveries_total_attempts_non_negative"),
        "deliveries",
        "total_attempts >= 0",
    )

    conn = op.get_bind()
    with op.get_context().autocommit_block():
        while True:
            result = conn.execute(_BACKFILL_BATCH)
            if result.rowcount == 0:
                break
        op.create_index(
            "deliveries_due_by_endpoint",
            "deliveries",
            ["endpoint_id", "next_attempt_at", "id"],
            unique=False,
            postgresql_where=sa.text("status IN ('pending', 'retrying')"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "deliveries_due_by_endpoint",
            table_name="deliveries",
            postgresql_where=sa.text("status IN ('pending', 'retrying')"),
            postgresql_concurrently=True,
        )
    op.drop_constraint(
        op.f("ck_deliveries_total_attempts_non_negative"),
        "deliveries",
        type_="check",
    )
    op.drop_column("deliveries", "total_attempts")
    op.drop_column("endpoints", "throttled_until")
