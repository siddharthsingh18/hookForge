"""phase 4 endpoint lifecycle, soft delete, event options, outbox, and usage metering

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-01 15:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("plan", sa.String(length=30), server_default="free", nullable=False),
    )
    op.execute(
        """
        ALTER TABLE organizations
        ADD CONSTRAINT ck_organizations_plan_valid
        CHECK (plan IN ('free', 'pro', 'enterprise')) NOT VALID
        """
    )
    op.execute("ALTER TABLE organizations VALIDATE CONSTRAINT ck_organizations_plan_valid")

    op.add_column(
        "endpoints",
        sa.Column(
            "custom_headers",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
    )
    op.add_column(
        "endpoints",
        sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "endpoints",
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "endpoints",
        sa.Column("disabled_reason", sa.String(length=100), nullable=True),
    )
    op.add_column(
        "endpoints",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    with op.get_context().autocommit_block():
        op.create_index(
            "ix_endpoints_org_id_active",
            "endpoints",
            ["org_id", sa.literal_column("created_at DESC")],
            unique=False,
            postgresql_concurrently=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
        )

    op.add_column("events", sa.Column("raw_payload", sa.Text(), nullable=True))
    op.add_column(
        "events",
        sa.Column("deliver_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "email_outbox",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=50), nullable=False),
        sa.Column("dedup_key", sa.String(length=255), nullable=False),
        sa.Column("to_email", sa.String(length=320), nullable=False),
        sa.Column("subject", sa.String(length=300), nullable=False),
        sa.Column("text_body", sa.Text(), nullable=False),
        sa.Column("scrub_after_send", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("status", sa.String(length=20), server_default="pending", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_email_outbox_attempts_non_negative")),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'failed')",
            name=op.f("ck_email_outbox_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_email_outbox_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_email_outbox")),
        sa.UniqueConstraint("dedup_key", name=op.f("uq_email_outbox_dedup_key")),
    )
    op.create_index(op.f("ix_email_outbox_org_id"), "email_outbox", ["org_id"], unique=False)
    op.create_index(
        "ix_email_outbox_pending_due",
        "email_outbox",
        ["next_attempt_at", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "usage_daily",
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("events_ingested", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("deliveries_created", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("deliveries_succeeded", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("deliveries_failed", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("attempts_made", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f("fk_usage_daily_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("org_id", "day", name=op.f("pk_usage_daily")),
    )


def downgrade() -> None:
    op.drop_table("usage_daily")
    op.drop_index(
        "ix_email_outbox_pending_due",
        table_name="email_outbox",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index(op.f("ix_email_outbox_org_id"), table_name="email_outbox")
    op.drop_table("email_outbox")

    op.drop_column("events", "deliver_at")
    op.drop_column("events", "raw_payload")

    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_endpoints_org_id_active",
            table_name="endpoints",
            postgresql_concurrently=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
        )
    op.drop_column("endpoints", "deleted_at")
    op.drop_column("endpoints", "disabled_reason")
    op.drop_column("endpoints", "disabled_at")
    op.drop_column("endpoints", "first_failed_at")
    op.drop_column("endpoints", "custom_headers")

    op.execute("ALTER TABLE organizations DROP CONSTRAINT ck_organizations_plan_valid")
    op.drop_column("organizations", "plan")
