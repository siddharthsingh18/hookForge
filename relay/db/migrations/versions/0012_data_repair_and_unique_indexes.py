"""repair duplicate attempts, delivery counters/locks, email case; build unique indexes

Revision ID: 0012
Revises: 0011
Create Date: 2027-01-02 21:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from relay.db.migration_helpers import (
    attach_unique_using_index,
    autocommit_lock_timeout,
    create_index_concurrently,
    run_batched,
    set_local_lock_timeout,
)

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RENUMBER_ATTEMPT_DUPLICATES = sa.text(
    """
    WITH dup_deliveries AS (
        SELECT delivery_id
        FROM attempts
        GROUP BY delivery_id, attempt_number
        HAVING count(*) > 1
        ORDER BY delivery_id
        LIMIT :batch_size
    ),
    ranked AS (
        SELECT a.id,
               row_number() OVER (
                   PARTITION BY a.delivery_id
                   ORDER BY a.started_at, a.attempt_number, a.id
               ) AS new_num
        FROM attempts a
        WHERE a.delivery_id IN (SELECT delivery_id FROM dup_deliveries)
    )
    UPDATE attempts a
    SET attempt_number = r.new_num
    FROM ranked r
    WHERE a.id = r.id
      AND a.attempt_number <> r.new_num
    """
)

_SYNC_TOTAL_ATTEMPTS = sa.text(
    """
    WITH max_att AS (
        SELECT delivery_id, max(attempt_number) AS max_num
        FROM attempts
        GROUP BY delivery_id
    ),
    target AS (
        SELECT d.id, GREATEST(d.attempts, COALESCE(m.max_num, 0)) AS target_total
        FROM deliveries d
        LEFT JOIN max_att m ON m.delivery_id = d.id
        WHERE d.total_attempts < GREATEST(d.attempts, COALESCE(m.max_num, 0))
        LIMIT :batch_size
    )
    UPDATE deliveries d
    SET total_attempts = t.target_total
    FROM target t
    WHERE d.id = t.id
    """
)

_REPAIR_IN_FLIGHT_LOCKS = sa.text(
    """
    WITH target AS (
        SELECT id
        FROM deliveries
        WHERE (status = 'in_flight' AND (locked_by IS NULL OR locked_until IS NULL))
           OR (status <> 'in_flight' AND (locked_by IS NOT NULL OR locked_until IS NOT NULL))
        LIMIT :batch_size
    )
    UPDATE deliveries d
    SET status = CASE
            WHEN d.status = 'in_flight' THEN
                CASE WHEN d.attempts > 0 THEN 'retrying' ELSE 'pending' END
            ELSE d.status
        END,
        locked_by = NULL,
        locked_until = NULL
    FROM target t
    WHERE d.id = t.id
    """
)

_LOWERCASE_VERIF_EMAIL = sa.text(
    """
    WITH target AS (
        SELECT id FROM email_verification_tokens WHERE email <> lower(email) LIMIT :batch_size
    )
    UPDATE email_verification_tokens e SET email = lower(e.email) FROM target t WHERE e.id = t.id
    """
)

_LOWERCASE_OUTBOX_EMAIL = sa.text(
    """
    WITH target AS (
        SELECT id FROM email_outbox WHERE to_email <> lower(to_email) LIMIT :batch_size
    )
    UPDATE email_outbox e SET to_email = lower(e.to_email) FROM target t WHERE e.id = t.id
    """
)


def upgrade() -> None:
    conn = op.get_bind()
    with op.get_context().autocommit_block():
        if not op.get_context().as_sql:
            run_batched(conn, _RENUMBER_ATTEMPT_DUPLICATES, batch_size=500)
            run_batched(conn, _SYNC_TOTAL_ATTEMPTS)
            run_batched(conn, _REPAIR_IN_FLIGHT_LOCKS)
            run_batched(conn, _LOWERCASE_VERIF_EMAIL)
            run_batched(conn, _LOWERCASE_OUTBOX_EMAIL)

        with autocommit_lock_timeout(conn):
            create_index_concurrently(
                "uq_attempts_delivery_id_attempt_number",
                "attempts",
                ["delivery_id", "attempt_number"],
                unique=True,
            )
            create_index_concurrently(
                "uq_events_org_id_id", "events", ["org_id", "id"], unique=True
            )
            create_index_concurrently(
                "uq_endpoints_org_id_id", "endpoints", ["org_id", "id"], unique=True
            )
            create_index_concurrently(
                "uq_deliveries_org_id_id", "deliveries", ["org_id", "id"], unique=True
            )

    attach_unique_using_index(
        conn,
        "attempts",
        "uq_attempts_delivery_id_attempt_number",
        "uq_attempts_delivery_id_attempt_number",
    )
    attach_unique_using_index(conn, "events", "uq_events_org_id_id", "uq_events_org_id_id")
    attach_unique_using_index(conn, "endpoints", "uq_endpoints_org_id_id", "uq_endpoints_org_id_id")
    attach_unique_using_index(
        conn, "deliveries", "uq_deliveries_org_id_id", "uq_deliveries_org_id_id"
    )


def downgrade() -> None:
    conn = op.get_bind()
    set_local_lock_timeout(conn)
    op.drop_constraint("uq_deliveries_org_id_id", "deliveries", type_="unique")
    op.drop_constraint("uq_endpoints_org_id_id", "endpoints", type_="unique")
    op.drop_constraint("uq_events_org_id_id", "events", type_="unique")
    op.drop_constraint("uq_attempts_delivery_id_attempt_number", "attempts", type_="unique")
