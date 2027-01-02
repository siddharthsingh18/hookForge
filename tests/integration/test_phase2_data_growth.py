"""Phase 2 tests: attempt org_id, stats/health cache, multi-table retention, and chunked replay."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from relay.core.config import DEV_ENCRYPTION_KEY
from relay.core.crypto import SecretBox
from relay.db.models import Attempt, AuditLog, Delivery, Invitation, RefreshToken
from relay.domain.enums import DeliveryStatus
from relay.main import create_app
from relay.services import deliveries as delivery_service
from relay.services import retention
from relay.services.deliveries import DeliveryFilter
from relay.worker.maintenance import MaintenanceWorker
from tests.conftest import TEST_REDIS_URL, make_settings
from tests.integration.helpers import create_api_key, create_endpoint, register

pytestmark = pytest.mark.integration


# ---------------------------------------------- stats & endpoint health caching
async def test_stats_overview_and_endpoint_health_cache_and_invalidate(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    app = create_app(make_settings(stats_cache_ttl_seconds=30))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as other_client,
    ):
        reg = await register(client)
        org_id = uuid.UUID(reg["organizations"][0]["id"])
        key = await create_api_key(client)
        ep = await create_endpoint(client)
        await client.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {}},
            headers={"Authorization": f"Bearer {key}"},
        )
        delivery = await session.scalar(select(Delivery))
        assert delivery is not None
        session.add(
            Attempt(
                org_id=org_id,
                delivery_id=delivery.id,
                attempt_number=1,
                duration_ms=25,
                status_code=200,
            )
        )
        await session.commit()

        # First call warms Redis caches.
        ov1 = await client.get("/v1/stats/overview")
        eh1 = await client.get("/v1/endpoints/health")
        assert ov1.status_code == eh1.status_code == 200
        assert ov1.json()["attempts"] == 1
        assert len(eh1.json()) == 1

        # Second call hits Redis with zero queries against attempts/deliveries.
        queries: list[str] = []

        def capture(_conn: object, _cursor: object, stmt: str, *_args: object) -> None:
            queries.append(stmt)

        event.listen(app.state.engine.sync_engine, "before_cursor_execute", capture)
        try:
            ov2 = await client.get("/v1/stats/overview")
            eh2 = await client.get("/v1/endpoints/health")
        finally:
            event.remove(app.state.engine.sync_engine, "before_cursor_execute", capture)

        assert ov2.json() == ov1.json()
        assert eh2.json() == eh1.json()
        assert not any("FROM attempts" in q or "FROM deliveries" in q for q in queries)

        # Cross-tenant isolation: Org B does not get Org A's cached stats.
        await register(other_client, "b@example.com", "Org B")
        assert (await other_client.get("/v1/stats/overview")).json()["attempts"] == 0
        assert (await other_client.get("/v1/endpoints/health")).json() == []

        # Deleting the endpoint invalidates both caches.
        assert (await client.delete(f"/v1/endpoints/{ep['id']}")).status_code == 204
        assert (await client.get("/v1/endpoints/health")).json() == []


async def test_stats_overview_falls_back_to_postgres_when_redis_is_down(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings(redis_url="redis://127.0.0.1:1/0", stats_cache_ttl_seconds=30))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        resp = await client.get("/v1/stats/overview")
        health = await client.get("/v1/endpoints/health")
        assert resp.status_code == health.status_code == 200


# ----------------------------------------- multi-table retention & stop checks
async def test_retention_purges_expired_tokens_invitations_and_audit_logs(
    client: AsyncClient, engine: AsyncEngine, session: AsyncSession
) -> None:
    reg = await register(client)
    user_id = uuid.UUID(reg["user"]["id"])
    org_id = uuid.UUID(reg["organizations"][0]["id"])
    now = datetime.now(UTC)
    old = now - timedelta(days=40)
    recent = now - timedelta(days=2)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    session.add_all(
        [
            # Old expired & old revoked refresh tokens -> purged.
            RefreshToken(
                user_id=user_id, family_id=uuid.uuid4(), token_hash="a" * 64, expires_at=old
            ),
            RefreshToken(
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash="b" * 64,
                expires_at=now + timedelta(days=10),
                revoked_at=old,
            ),
            # Recent expired (within retention) & active -> kept.
            RefreshToken(
                user_id=user_id, family_id=uuid.uuid4(), token_hash="c" * 64, expires_at=recent
            ),
            # Invitations: old expired, old accepted, and active pending.
            Invitation(
                org_id=org_id,
                email="exp@example.com",
                role="viewer",
                token_hash="d" * 64,
                expires_at=old,
            ),
            Invitation(
                org_id=org_id,
                email="acc@example.com",
                role="viewer",
                token_hash="e" * 64,
                expires_at=now + timedelta(days=10),
                accepted_at=old,
            ),
            Invitation(
                org_id=org_id,
                email="live@example.com",
                role="viewer",
                token_hash="f" * 64,
                expires_at=now + timedelta(days=5),
            ),
            # Audit log: old -> purged, recent -> kept.
            AuditLog(org_id=org_id, action="old.action", target_type="org", target_id="1", at=old),
        ]
    )
    await session.commit()

    cutoff = now - timedelta(days=7)
    assert await retention.purge_expired_refresh_tokens(sessions, cutoff=cutoff, batch_size=1) == 2
    assert await retention.purge_old_invitations(sessions, cutoff=cutoff, batch_size=1) == 2
    assert await retention.purge_old_audit_logs(sessions, cutoff=cutoff, batch_size=10) == 1

    # Active + recently expired refresh token remain (1 from register + 1 recent).
    remaining_tokens = (await session.scalars(select(RefreshToken.token_hash))).all()
    assert "c" * 64 in remaining_tokens
    assert "a" * 64 not in remaining_tokens
    assert "b" * 64 not in remaining_tokens

    remaining_invites = (await session.scalars(select(Invitation.email))).all()
    assert remaining_invites == ["live@example.com"]

    remaining_actions = (await session.scalars(select(AuditLog.action))).all()
    assert "old.action" not in remaining_actions
    assert "organization.created" in remaining_actions


async def test_purge_loops_and_maintenance_worker_stop_promptly_on_shutdown(
    client: AsyncClient, engine: AsyncEngine, session: AsyncSession
) -> None:
    reg = await register(client)
    org_id = uuid.UUID(reg["organizations"][0]["id"])
    old = datetime.now(UTC) - timedelta(days=100)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    for i in range(5):
        session.add(
            AuditLog(org_id=org_id, action=f"old.{i}", target_type="org", target_id=str(i), at=old)
        )
    await session.commit()

    calls = 0

    def stop_after_one() -> bool:
        nonlocal calls
        calls += 1
        return calls > 1

    deleted = await retention.purge_old_audit_logs(
        sessions,
        cutoff=datetime.now(UTC) - timedelta(days=30),
        batch_size=2,
        should_stop=stop_after_one,
    )
    assert deleted == 2

    # MaintenanceWorker requested to stop skips remaining purge steps cleanly.
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        worker = MaintenanceWorker(
            sessions=sessions,
            settings=make_settings(retention_batch_size=2),
            box=SecretBox(DEV_ENCRYPTION_KEY),
            redis=redis,
        )
        worker.request_stop()
        await worker.tick()
    finally:
        await redis.aclose()
    remaining_audits = await session.scalar(select(func.count()).select_from(AuditLog))
    assert remaining_audits is not None
    assert remaining_audits >= 3


# -------------------------------------------- chunked staggered bulk replay
async def test_bulk_replay_chunks_commits_and_staggers_next_attempt_at(
    client: AsyncClient, other_client: AsyncClient, session: AsyncSession
) -> None:
    reg_a = await register(client, "a@example.com", "Org A")
    org_a = uuid.UUID(reg_a["organizations"][0]["id"])
    user_a = uuid.UUID(reg_a["user"]["id"])
    key_a = await create_api_key(client)
    ep_fast = await create_endpoint(client, url="https://fast.example.test/h")
    ep_slow = await create_endpoint(client, url="https://slow.example.test/h", rate_limit_per_sec=2)

    await register(other_client, "b@example.com", "Org B")
    key_b = await create_api_key(other_client)
    await create_endpoint(other_client, url="https://orgb.example.test/h")

    for i in range(5):
        await client.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"i": i}},
            headers={"Authorization": f"Bearer {key_a}"},
        )
    await other_client.post(
        "/v1/events",
        json={"type": "order.paid", "payload": {"i": 99}},
        headers={"Authorization": f"Bearer {key_b}"},
    )
    await session.execute(
        text(
            "UPDATE deliveries SET status = 'dead', attempts = 7, "
            "total_attempts = GREATEST(total_attempts, 7)"
        )
    )
    await session.commit()

    now = datetime.now(UTC)
    replayed = await delivery_service.replay_matching(
        session,
        org_id=org_a,
        filters=DeliveryFilter(status=DeliveryStatus.DEAD),
        actor_user_id=user_a,
        now=now,
        chunk_size=3,
        stagger_per_second=10,
    )
    assert replayed == 10  # 5 events * 2 endpoints in Org A

    session.expire_all()
    fast_times = list(
        await session.scalars(
            select(Delivery.next_attempt_at)
            .where(Delivery.endpoint_id == uuid.UUID(ep_fast["id"]))
            .order_by(Delivery.next_attempt_at)
        )
    )
    slow_times = list(
        await session.scalars(
            select(Delivery.next_attempt_at)
            .where(Delivery.endpoint_id == uuid.UUID(ep_slow["id"]))
            .order_by(Delivery.next_attempt_at)
        )
    )
    # Fast endpoint staggered at 10/s (0.0s..0.4s); slow endpoint capped at 2/s (0.0s..2.0s).
    assert fast_times[0] == now
    assert (fast_times[-1] - fast_times[0]).total_seconds() == pytest.approx(0.4, abs=0.01)
    assert (slow_times[-1] - slow_times[0]).total_seconds() == pytest.approx(2.0, abs=0.01)

    # Org B's dead delivery was untouched.
    org_b_statuses = list(
        await session.scalars(select(Delivery.status).where(Delivery.org_id != org_a))
    )
    assert org_b_statuses == ["dead"]
