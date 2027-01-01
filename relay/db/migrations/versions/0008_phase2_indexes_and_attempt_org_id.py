"""phase 2 indexes and attempt.org_id denormalisation

Revision ID: 0008
Revises: 0007
Create Date: 2027-01-01 14:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_ATTEMPT_ORG = sa.text(
    """
    WITH target AS (
        SELECT id, delivery_id
        FROM attempts
        WHERE org_id IS NULL
        LIMIT 5000
    )
    UPDATE attempts a
    SET org_id = d.org_id
    FROM target t
    JOIN deliveries d ON d.id = t.delivery_id
    WHERE a.id = t.id
    """
)


def upgrade() -> None:
    op.add_column("attempts", sa.Column("org_id", sa.Uuid(), nullable=True))

    conn = op.get_bind()
    with op.get_context().autocommit_block():
        while True:
            result = conn.execute(_BACKFILL_ATTEMPT_ORG)
            if result.rowcount == 0:
                break

    op.execute(
        """
        ALTER TABLE attempts
        ADD CONSTRAINT fk_attempts_org_id_organizations
        FOREIGN KEY (org_id) REFERENCES organizations(id) ON DELETE CASCADE NOT VALID
        """
    )
    op.execute("ALTER TABLE attempts VALIDATE CONSTRAINT fk_attempts_org_id_organizations")
    op.alter_column("attempts", "org_id", nullable=False)

    with op.get_context().autocommit_block():
        op.create_index(
            "ix_deliveries_org_id_status_created_at",
            "deliveries",
            [
                "org_id",
                "status",
                sa.literal_column("created_at DESC"),
                sa.literal_column("id DESC"),
            ],
            unique=False,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_attempts_org_id_started_at",
            "attempts",
            ["org_id", sa.literal_column("started_at DESC")],
            unique=False,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_refresh_tokens_expires_at",
            "refresh_tokens",
            ["expires_at"],
            unique=False,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_invitations_expires_at",
            "invitations",
            ["expires_at"],
            unique=False,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_audit_log_at",
            "audit_log",
            ["at"],
            unique=False,
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("ix_audit_log_at", table_name="audit_log", postgresql_concurrently=True)
        op.drop_index(
            "ix_invitations_expires_at", table_name="invitations", postgresql_concurrently=True
        )
        op.drop_index(
            "ix_refresh_tokens_expires_at",
            table_name="refresh_tokens",
            postgresql_concurrently=True,
        )
        op.drop_index(
            "ix_attempts_org_id_started_at", table_name="attempts", postgresql_concurrently=True
        )
        op.drop_index(
            "ix_deliveries_org_id_status_created_at",
            table_name="deliveries",
            postgresql_concurrently=True,
        )
    op.drop_constraint(op.f("fk_attempts_org_id_organizations"), "attempts", type_="foreignkey")
    op.drop_column("attempts", "org_id")
