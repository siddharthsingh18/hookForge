"""part C integrity constraints: composite tenant FKs and row-level CHECK invariants

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-02 21:55:00.000000
"""

from collections.abc import Sequence

from alembic import op

from relay.db.migration_helpers import add_and_validate_constraint, drop_constraint_if_exists

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()

    # Validate composite tenant-consistent FKs before dropping legacy single-column FKs.
    add_and_validate_constraint(
        conn,
        "deliveries",
        "fk_deliveries_org_id_event_id_events",
        "FOREIGN KEY (org_id, event_id) REFERENCES events (org_id, id) ON DELETE CASCADE",
    )
    add_and_validate_constraint(
        conn,
        "deliveries",
        "fk_deliveries_org_id_endpoint_id_endpoints",
        "FOREIGN KEY (org_id, endpoint_id) REFERENCES endpoints (org_id, id) ON DELETE CASCADE",
    )
    add_and_validate_constraint(
        conn,
        "attempts",
        "fk_attempts_org_id_delivery_id_deliveries",
        "FOREIGN KEY (org_id, delivery_id) REFERENCES deliveries (org_id, id) ON DELETE CASCADE",
    )

    drop_constraint_if_exists(conn, "deliveries", "fk_deliveries_event_id_events")
    drop_constraint_if_exists(conn, "deliveries", "fk_deliveries_endpoint_id_endpoints")
    drop_constraint_if_exists(conn, "attempts", "fk_attempts_delivery_id_deliveries")

    add_and_validate_constraint(
        conn,
        "api_keys",
        "ck_api_keys_scopes_valid",
        "CHECK (array_position(scopes, NULL) IS NULL "
        "AND scopes <@ ARRAY['events:write', 'events:read', 'endpoints:read', "
        "'endpoints:write']::varchar(50)[])",
    )
    add_and_validate_constraint(
        conn,
        "endpoints",
        "ck_endpoints_custom_headers_object",
        "CHECK (jsonb_typeof(custom_headers) = 'object')",
    )
    add_and_validate_constraint(
        conn,
        "endpoints",
        "ck_endpoints_disabled_reason_valid",
        "CHECK (disabled_reason IS NULL "
        "OR disabled_reason IN ('http_410_gone', 'prolonged_failure', 'deleted'))",
    )
    add_and_validate_constraint(
        conn,
        "deliveries",
        "ck_deliveries_total_attempts_ge_attempts",
        "CHECK (total_attempts >= attempts)",
    )
    add_and_validate_constraint(
        conn,
        "deliveries",
        "ck_deliveries_in_flight_lock_consistent",
        "CHECK ((status = 'in_flight' AND locked_by IS NOT NULL AND locked_until IS NOT NULL) "
        "OR (status <> 'in_flight' AND locked_by IS NULL AND locked_until IS NULL))",
    )
    add_and_validate_constraint(
        conn,
        "email_verification_tokens",
        "ck_email_verification_tokens_email_lowercase",
        "CHECK (email = lower(email))",
    )
    add_and_validate_constraint(
        conn,
        "email_outbox",
        "ck_email_outbox_to_email_lowercase",
        "CHECK (to_email = lower(to_email))",
    )


def downgrade() -> None:
    conn = op.get_bind()

    drop_constraint_if_exists(conn, "email_outbox", "ck_email_outbox_to_email_lowercase")
    drop_constraint_if_exists(
        conn, "email_verification_tokens", "ck_email_verification_tokens_email_lowercase"
    )
    drop_constraint_if_exists(conn, "deliveries", "ck_deliveries_in_flight_lock_consistent")
    drop_constraint_if_exists(conn, "deliveries", "ck_deliveries_total_attempts_ge_attempts")
    drop_constraint_if_exists(conn, "endpoints", "ck_endpoints_disabled_reason_valid")
    drop_constraint_if_exists(conn, "endpoints", "ck_endpoints_custom_headers_object")
    drop_constraint_if_exists(conn, "api_keys", "ck_api_keys_scopes_valid")

    add_and_validate_constraint(
        conn,
        "deliveries",
        "fk_deliveries_event_id_events",
        "FOREIGN KEY (event_id) REFERENCES events (id) ON DELETE CASCADE",
    )
    add_and_validate_constraint(
        conn,
        "deliveries",
        "fk_deliveries_endpoint_id_endpoints",
        "FOREIGN KEY (endpoint_id) REFERENCES endpoints (id) ON DELETE CASCADE",
    )
    add_and_validate_constraint(
        conn,
        "attempts",
        "fk_attempts_delivery_id_deliveries",
        "FOREIGN KEY (delivery_id) REFERENCES deliveries (id) ON DELETE CASCADE",
    )

    drop_constraint_if_exists(conn, "attempts", "fk_attempts_org_id_delivery_id_deliveries")
    drop_constraint_if_exists(conn, "deliveries", "fk_deliveries_org_id_endpoint_id_endpoints")
    drop_constraint_if_exists(conn, "deliveries", "fk_deliveries_org_id_event_id_events")
