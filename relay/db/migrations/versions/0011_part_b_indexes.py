"""part B indexes: drop redundant mfa user index, add retention and event-type indexes

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-02 21:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from relay.db.migration_helpers import (
    autocommit_lock_timeout,
    create_index_concurrently,
    drop_index_concurrently,
)

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OUTBOX_WHERE = sa.text("status IN ('sent', 'failed')")


def upgrade() -> None:
    conn = op.get_bind()
    with op.get_context().autocommit_block(), autocommit_lock_timeout(conn):
        drop_index_concurrently("ix_mfa_recovery_codes_user_id", "mfa_recovery_codes")
        create_index_concurrently(
            "ix_email_outbox_retention",
            "email_outbox",
            ["created_at"],
            postgresql_where=_OUTBOX_WHERE,
        )
        create_index_concurrently(
            "ix_events_org_id_type_created_at",
            "events",
            ["org_id", "type", sa.literal_column("created_at DESC"), sa.literal_column("id DESC")],
        )
        create_index_concurrently("ix_events_created_at", "events", ["created_at"])


def downgrade() -> None:
    conn = op.get_bind()
    with op.get_context().autocommit_block(), autocommit_lock_timeout(conn):
        drop_index_concurrently("ix_events_created_at", "events")
        drop_index_concurrently("ix_events_org_id_type_created_at", "events")
        drop_index_concurrently(
            "ix_email_outbox_retention", "email_outbox", postgresql_where=_OUTBOX_WHERE
        )
        create_index_concurrently(
            "ix_mfa_recovery_codes_user_id", "mfa_recovery_codes", ["user_id"]
        )
