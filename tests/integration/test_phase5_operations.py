"""Phase 5 operational hardening tests: advisory-locked migrations, metrics, and collectors."""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from relay.db.migrate import MIGRATION_LOCK_KEY, migration_advisory_lock, run_migrations
from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.integration


def _enter_advisory_lock_blocking() -> None:
    with migration_advisory_lock(
        TEST_DATABASE_URL, timeout_seconds=0.25, poll_interval_seconds=0.05
    ):
        pass


async def test_migration_advisory_lock_blocks_and_releases(engine: AsyncEngine) -> None:
    holder = create_async_engine(
        TEST_DATABASE_URL, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with holder.connect() as conn:
            acquired = await conn.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
            )
            assert acquired is True
            try:
                with pytest.raises(TimeoutError, match="advisory lock"):
                    await asyncio.to_thread(_enter_advisory_lock_blocking)
            finally:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY}
                )
    finally:
        await holder.dispose()

    # Once released, run_migrations acquires the lock, completes cleanly, and unlocks on exit.
    await asyncio.to_thread(
        run_migrations,
        "upgrade",
        "head",
        database_url=TEST_DATABASE_URL,
        lock_timeout_seconds=2.0,
    )
    async with engine.connect() as check_conn:
        free = await check_conn.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK_KEY}
        )
        assert free is True
        await check_conn.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY}
        )
