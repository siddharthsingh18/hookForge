"""Phase 4 tests: async notifications without floods, exportable audit logs, and usage/quotas."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from relay.core.email import InMemoryEmailSender
from relay.db.models import (
    Attempt,
    AuditLog,
    Delivery,
    EmailOutbox,
    Event,
    Organization,
)
from relay.domain.enums import DeliveryStatus, PlanTier
from relay.main import create_app
from relay.services import notifications, usage
from relay.services.retention import purge_old_audit_logs_by_plan, purge_old_events_by_plan
from relay.worker.maintenance import EmailOutboxWorker, MaintenanceWorker
from tests.conftest import TEST_REDIS_URL, make_settings
from tests.integration.helpers import bearer, create_api_key, create_endpoint, register

pytestmark = pytest.mark.integration


class _FlakySender:
    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.sent: list[Any] = []
        self.attempts = 0

    async def send(self, message: Any) -> None:
        self.attempts += 1
        if self.attempts <= self.fail_times:
            raise RuntimeError("smtp hiccup")
        self.sent.append(message)


async def test_invitation_email_dispatched_and_alert_flood_deduplicated(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    sender = InMemoryEmailSender()
    app = create_app(make_settings(notification_alert_cooldown_seconds=3600), email_sender=sender)
    assert app.title == "hookForge"
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        reg = await register(client, "boss@example.com", "Alert Org")
        org_id = uuid.UUID(reg["organizations"][0]["id"])

        # Invitation dispatches email asynchronously via EmailOutbox and scrubs token after send.
        inv = await client.post(
            "/v1/orgs/current/invitations",
            json={"email": "invitee@example.com", "role": "developer"},
        )
        assert inv.status_code == 201
        token = inv.json()["token"]

        inv_emails = [m for m in sender.sent if m.tag == "team.invitation"]
        assert len(inv_emails) == 1
        assert inv_emails[0].to == "invitee@example.com"
        assert inv_emails[0].subject == "You have been invited to Alert Org on hookForge"
        assert token in inv_emails[0].text_body

        outbox_row = await session.scalar(
            select(EmailOutbox).where(EmailOutbox.kind == "team.invitation")
        )
        assert outbox_row is not None
        assert outbox_row.status == "sent"
        assert outbox_row.text_body == "[sent]"
        assert token not in outbox_row.text_body

        # Enqueue 5 dead-delivery alerts & 3 breaker-open alerts inside the same cooldown window.
        ep_id = uuid.uuid4()
        now = datetime.now(UTC)
        for idx in range(5):
            await notifications.enqueue_dead_delivery_alert(
                session,
                org_id=org_id,
                endpoint_id=ep_id,
                endpoint_url="https://hooks.example.com/slow",
                delivery_id=uuid.uuid4(),
                event_type="order.paid",
                error=f"timeout #{idx}",
                cooldown_seconds=3600,
                now=now + timedelta(seconds=idx),
            )
        for idx in range(3):
            await notifications.enqueue_breaker_opened_alert(
                session,
                org_id=org_id,
                endpoint_id=ep_id,
                endpoint_url="https://hooks.example.com/slow",
                consecutive_failures=5 + idx,
                cooldown_seconds=3600,
                now=now + timedelta(seconds=idx),
            )
        await session.commit()

        worker = EmailOutboxWorker(
            sessions=sessions, sender=sender, poll_interval=10, clock=lambda: now
        )
        await worker.tick()

        dead_alerts = [m for m in sender.sent if m.tag == "delivery.dead"]
        breaker_alerts = [m for m in sender.sent if m.tag == "endpoint.breaker_opened"]
        assert len(dead_alerts) == 1
        assert len(breaker_alerts) == 1
        assert breaker_alerts[0].text_body.startswith("hookForge opened the circuit breaker")
        assert dead_alerts[0].to == "boss@example.com"

        # Flaky SMTP sender retries and eventually marks failed or succeeds on retry.
        flaky = _FlakySender(fail_times=1)
        await notifications.enqueue_email(
            session,
            org_id=org_id,
            kind="test.retry",
            dedup_key="retry-1",
            to_email="boss@example.com",
            subject="Retry test",
            text_body="hello",
            now=now,
        )
        await session.commit()
        sent, failed = await notifications.flush_email_outbox(sessions, flaky, clock=lambda: now)
        assert (sent, failed) == (0, 1)
        sent2, failed2 = await notifications.flush_email_outbox(
            sessions, flaky, clock=lambda: now + timedelta(minutes=2)
        )
        assert (sent2, failed2) == (1, 0)
        assert len(flaky.sent) == 1


async def test_audit_logs_pagination_filters_cross_tenant_isolation_and_export(
    client: AsyncClient, other_client: AsyncClient, session: AsyncSession
) -> None:
    org_a = await register(client, "audita@example.com", "=CalcOrgA")
    org_a_id = uuid.UUID(org_a["organizations"][0]["id"])
    await create_api_key(client, "first")
    await create_api_key(client, "second")
    await create_endpoint(client, url="https://hooks.example.com/a1")

    await register(other_client, "auditb@example.com", "Org B")
    await create_api_key(other_client, "other-key")

    # Add a formula-injection action string row to verify CSV escaping cleanly.
    session.add(
        AuditLog(
            org_id=org_a_id,
            actor_user_id=None,
            action="=CMD|'/C calc'!A0",
            target_type="custom",
            target_id="+123",
            details={"formula": "@SUM(1,1)"},
        )
    )
    await session.commit()

    # Tenant-scoped keyset pagination returns only Org A logs.
    seen_ids: list[str] = []
    seen_actions: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await client.get("/v1/audit-logs", params=params)).json()
        seen_ids.extend(item["id"] for item in page["items"])
        seen_actions.extend(item["action"] for item in page["items"])
        assert all(item["org_id"] == str(org_a_id) for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen_ids) == len(set(seen_ids)) == 5
    assert "other-key" not in str(seen_actions)

    # Filter by target_type.
    ep_only = (await client.get("/v1/audit-logs", params={"target_type": "endpoint"})).json()
    assert [i["action"] for i in ep_only["items"]] == ["endpoint.created"]

    # Export NDJSON & CSV with formula neutralization.
    ndjson_resp = await client.get("/v1/audit-logs", params={"format": "ndjson"})
    assert ndjson_resp.status_code == 200
    assert ndjson_resp.headers["content-type"].startswith("application/x-ndjson")
    assert len(ndjson_resp.text.strip().splitlines()) == 5

    csv_resp = await client.get("/v1/audit-logs", params={"format": "csv"})
    assert csv_resp.status_code == 200
    assert 'attachment; filename="audit-logs.csv"' in csv_resp.headers["content-disposition"]
    assert "'=CMD" in csv_resp.text
    assert "'+123" in csv_resp.text


async def test_usage_metering_quotas_and_per_plan_retention(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    app = create_app(
        make_settings(
            plan_free_monthly_events=3,
            plan_pro_monthly_events=10,
            plan_free_max_endpoints=1,
            retention_days=30,
            audit_log_retention_days=30,
            plan_pro_retention_days=90,
            plan_pro_audit_retention_days=90,
        )
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)

    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as pro_client,
        ):
            reg = await register(client, "quota@example.com", "Free Org")
            org_id = uuid.UUID(reg["organizations"][0]["id"])
            key = await create_api_key(client)

            # Max endpoint quota on free tier = 1; soft-delete frees the slot!
            ep1 = await create_endpoint(client, url="https://hooks.example.com/1")
            ep2_blocked = await client.post(
                "/v1/endpoints", json={"url": "https://hooks.example.com/2"}
            )
            assert ep2_blocked.status_code == 429
            assert ep2_blocked.json()["code"] == "endpoint_quota_exceeded"
            await client.delete(f"/v1/endpoints/{ep1['id']}")
            ep1_new = await create_endpoint(client, url="https://hooks.example.com/1b")
            assert ep1_new["id"] != ep1["id"]

            # Monthly quota = 3; replay does not consume quota; 4th -> 429.
            batch = await client.post(
                "/v1/events/batch",
                headers=bearer(key),
                json={
                    "items": [
                        {"type": "e.1", "payload": {"i": 1}, "idempotency_key": "k1"},
                        {"type": "e.2", "payload": {"i": 2}},
                        {"type": "e.1", "payload": {"i": 1}, "idempotency_key": "k1"},  # replay
                    ]
                },
            )
            assert batch.status_code == 200
            assert (batch.json()["created"], batch.json()["replayed"]) == (2, 1)

            third = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "e.3", "payload": {"i": 3}},
            )
            assert third.status_code == 201

            fourth = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "e.4", "payload": {"i": 4}},
            )
            assert fourth.status_code == 429
            assert fourth.json()["code"] == "monthly_quota_exceeded"

            # Usage endpoint combines live Redis deltas; flush writes to usage_daily cleanly.
            u_live = (await client.get("/v1/orgs/current/usage")).json()
            assert u_live["plan"] == "free"
            assert u_live["usage"]["events_ingested"] == 3
            assert u_live["usage"]["deliveries_created"] == 3
            assert u_live["usage"]["active_endpoints"] == 1
            assert u_live["limits"]["monthly_events"] == 3

            assert await usage.flush_usage(sessions, redis) >= 1
            u_flushed = (await client.get("/v1/orgs/current/usage")).json()
            assert u_flushed["usage"]["events_ingested"] == 3

            # Upgrade to PRO lifts quota cleanly once plan cache clears.
            await session.execute(
                update(Organization).where(Organization.id == org_id).values(plan=PlanTier.PRO)
            )
            await session.commit()
            await usage.invalidate_org_plan_cache(redis, org_id)
            assert (
                await client.post(
                    "/v1/events",
                    headers=bearer(key),
                    json={"type": "e.4", "payload": {"i": 4}},
                )
            ).status_code == 201

            # Per-plan retention: free event/audit older than 30d deleted; pro 60d kept!
            pro_reg = await register(pro_client, "pro@example.com", "Pro Org")
            pro_id = uuid.UUID(pro_reg["organizations"][0]["id"])
            await session.execute(
                update(Organization).where(Organization.id == org_id).values(plan=PlanTier.FREE)
            )
            await session.execute(
                update(Organization).where(Organization.id == pro_id).values(plan=PlanTier.PRO)
            )
            now = datetime.now(UTC)
            old_60d = now - timedelta(days=60)
            ev_free = Event(org_id=org_id, type="old", payload={}, created_at=old_60d)
            ev_pro = Event(org_id=pro_id, type="old", payload={}, created_at=old_60d)
            aud_free = AuditLog(
                org_id=org_id,
                actor_user_id=None,
                action="old.free",
                target_type="t",
                target_id="1",
                at=old_60d,
            )
            aud_pro = AuditLog(
                org_id=pro_id,
                actor_user_id=None,
                action="old.pro",
                target_type="t",
                target_id="1",
                at=old_60d,
            )
            session.add_all([ev_free, ev_pro, aud_free, aud_pro])
            await session.execute(
                update(Delivery)
                .where(Delivery.org_id == org_id)
                .values(status=DeliveryStatus.SUCCEEDED)
            )
            await session.commit()
            ev_free_id, ev_pro_id = ev_free.id, ev_pro.id
            aud_free_id, aud_pro_id = aud_free.id, aud_pro.id

            deleted_ev = await purge_old_events_by_plan(
                sessions, now=now, free_days=30, pro_days=90, enterprise_days=365, batch_size=100
            )
            deleted_aud = await purge_old_audit_logs_by_plan(
                sessions, now=now, free_days=30, pro_days=90, enterprise_days=365, batch_size=100
            )
            assert deleted_ev >= 1
            assert deleted_aud >= 1

            session.expire_all()
            assert await session.get(Event, ev_free_id) is None
            assert await session.get(Event, ev_pro_id) is not None
            assert await session.get(AuditLog, aud_free_id) is None
            assert await session.get(AuditLog, aud_pro_id) is not None
    finally:
        await redis.aclose()
    _ = (Attempt, MaintenanceWorker, create_endpoint)
