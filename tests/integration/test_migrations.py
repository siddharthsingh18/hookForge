"""The migrations and the models must describe the same database."""

import asyncio

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.db.models import Base
from tests.integration.conftest import downgrade_database, upgrade_database

pytestmark = pytest.mark.integration


async def _table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as connection:
        result = await connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        return {row[0] for row in result}


async def test_migrations_create_every_model_table(engine: AsyncEngine) -> None:
    expected = {table.name for table in Base.metadata.sorted_tables}

    assert await _table_names(engine) == expected | {"alembic_version"}


async def test_models_have_not_drifted_from_migrations(engine: AsyncEngine) -> None:
    """If someone changes a model and forgets the migration, this fails and
    prints the missing operations."""

    def diff(connection: Connection) -> list[object]:
        context = MigrationContext.configure(connection)
        return list(compare_metadata(context, Base.metadata))

    async with engine.connect() as connection:
        differences = await connection.run_sync(diff)

    assert differences == []


async def test_downgrade_removes_everything_and_upgrade_restores_it(engine: AsyncEngine) -> None:
    try:
        await asyncio.to_thread(downgrade_database, "base")
        assert await _table_names(engine) == {"alembic_version"}
    finally:
        await asyncio.to_thread(upgrade_database)

    assert "deliveries" in await _table_names(engine)


async def test_0012_repairs_dirty_rows_and_unique_attempt_constraint_blocks_duplicates(
    engine: AsyncEngine,
) -> None:
    try:
        await asyncio.to_thread(downgrade_database, "0011")
        async with engine.begin() as conn:
            org_id = await conn.scalar(
                text("INSERT INTO organizations (name) VALUES ('Repair Org') RETURNING id")
            )
            user_id = await conn.scalar(
                text(
                    "INSERT INTO users (email, password_hash) "
                    "VALUES ('u@example.com', 'h') RETURNING id"
                )
            )
            ep_id = await conn.scalar(
                text(
                    "INSERT INTO endpoints (org_id, url) "
                    "VALUES (:org_id, 'https://example.com/h') RETURNING id"
                ),
                {"org_id": org_id},
            )
            ev_id = await conn.scalar(
                text(
                    "INSERT INTO events (org_id, type, payload) "
                    "VALUES (:org_id, 't', '{}'::jsonb) RETURNING id"
                ),
                {"org_id": org_id},
            )
            deliv_id = await conn.scalar(
                text(
                    "INSERT INTO deliveries (org_id, event_id, endpoint_id, status, attempts, "
                    "total_attempts, locked_by, locked_until) "
                    "VALUES (:org_id, :ev_id, :ep_id, 'in_flight', 2, 0, NULL, NULL) RETURNING id"
                ),
                {"org_id": org_id, "ev_id": ev_id, "ep_id": ep_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO attempts "
                    "(org_id, delivery_id, attempt_number, started_at, duration_ms) "
                    "VALUES "
                    "(:org_id, :deliv_id, 1, now() - interval '3 seconds', 10),"
                    "(:org_id, :deliv_id, 1, now() - interval '2 seconds', 11),"
                    "(:org_id, :deliv_id, 2, now() - interval '1 seconds', 12)"
                ),
                {"org_id": org_id, "deliv_id": deliv_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO email_verification_tokens "
                    "(user_id, email, token_hash, expires_at) "
                    "VALUES (:user_id, 'Mixed@Example.COM', "
                    "repeat('a', 64), now() + interval '1 day')"
                ),
                {"user_id": user_id},
            )
            await conn.execute(
                text(
                    "INSERT INTO email_outbox "
                    "(org_id, kind, dedup_key, to_email, subject, text_body) "
                    "VALUES (:org_id, 'k', 'd1', 'Owner@Example.COM', 's', 'b')"
                ),
                {"org_id": org_id},
            )

        await asyncio.to_thread(upgrade_database, "0012")
        async with engine.connect() as conn:
            nums = list(
                await conn.scalars(
                    text(
                        "SELECT attempt_number FROM attempts "
                        "WHERE delivery_id = :d ORDER BY started_at"
                    ),
                    {"d": deliv_id},
                )
            )
            assert nums == [1, 2, 3]
            row = (
                await conn.execute(
                    text(
                        "SELECT status, total_attempts, locked_by, locked_until "
                        "FROM deliveries WHERE id = :d"
                    ),
                    {"d": deliv_id},
                )
            ).one()
            assert row.status == "retrying"
            assert row.total_attempts == 3
            assert row.locked_by is None
            assert row.locked_until is None
            assert (
                await conn.scalar(text("SELECT email FROM email_verification_tokens"))
                == "mixed@example.com"
            )
            assert (
                await conn.scalar(text("SELECT to_email FROM email_outbox")) == "owner@example.com"
            )
    finally:
        await asyncio.to_thread(upgrade_database, "head")
