"""Phase 5 operational hardening tests: advisory-locked migrations, metrics, and collectors."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from relay.collector import create_collector_app
from relay.db.migrate import MIGRATION_LOCK_KEY, migration_advisory_lock, run_migrations
from relay.main import create_app
from tests.conftest import TEST_DATABASE_URL, make_settings
from tests.integration.helpers import bearer, create_api_key, create_endpoint, register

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


async def test_api_metrics_can_omit_queue_gauges_when_offloaded_to_collector(
    client: AsyncClient,
) -> None:
    app = create_app(make_settings(metrics_include_queue_gauges=False))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api_client,
    ):
        response = await api_client.get("/metrics")

    assert response.status_code == 200
    assert "relay_events_ingested_total" in response.text
    assert "relay_queue_depth" not in response.text
    assert "relay_oldest_pending_age_seconds" not in response.text
    assert "relay_breaker_open_endpoints" not in response.text


async def test_dedicated_collector_reports_queue_gauges_and_ignores_deleted_endpoints(
    client: AsyncClient, session: object
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    assert isinstance(session, AsyncSession)
    await register(client)
    key = await create_api_key(client)
    active_ep = await create_endpoint(client)
    deleted_ep = await create_endpoint(client)

    res = await client.post(
        "/v1/events",
        json={"type": "order.paid", "payload": {"n": 1}},
        headers=bearer(key),
    )
    assert res.status_code == 201

    await session.execute(
        text("UPDATE endpoints SET breaker_state = 'open' WHERE id = :id"),
        {"id": deleted_ep["id"]},
    )
    await session.execute(
        text("UPDATE endpoints SET breaker_state = 'open' WHERE id = :id"),
        {"id": active_ep["id"]},
    )
    await session.execute(
        text(
            "UPDATE deliveries SET next_attempt_at = now() - interval '60 seconds' "
            "WHERE endpoint_id = :id"
        ),
        {"id": deleted_ep["id"]},
    )
    await session.commit()

    del_res = await client.delete(f"/v1/endpoints/{deleted_ep['id']}")
    assert del_res.status_code == 204

    collector_app = create_collector_app(make_settings(collector_cache_seconds=0))
    assert collector_app.title == "hookForge Queue Collector"
    async with (
        collector_app.router.lifespan_context(collector_app),
        AsyncClient(
            transport=ASGITransport(app=collector_app), base_url="http://collector"
        ) as collector_client,
    ):
        assert (await collector_client.get("/healthz")).status_code == 200
        assert (await collector_client.get("/readyz")).status_code == 200
        scrape = await collector_client.get("/metrics")

    assert scrape.status_code == 200
    body = scrape.text
    assert 'relay_queue_depth{status="pending"} 1.0' in body
    assert "relay_breaker_open_endpoints 1.0" in body
    assert "relay_collector_up 1.0" in body
