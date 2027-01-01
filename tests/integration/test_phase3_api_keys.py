"""Phase 3 tests: API key expiry, scopes, rate limits, IP allowlists, and scoped endpoint ops."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.db.models import AuditLog
from relay.main import create_app
from tests.conftest import make_settings
from tests.integration.helpers import bearer, register

pytestmark = pytest.mark.integration


async def test_api_key_safe_defaults_expiry_and_patch_cache_invalidation(
    client: AsyncClient, other_client: AsyncClient
) -> None:
    await register(client, "keys@example.com", "Keys Org")

    # Legacy-shape create omits new fields -> safe defaults (events:write, no expiry/limit/CIDR).
    default_key = (await client.post("/v1/api-keys", json={"name": "legacy-default"})).json()
    assert default_key["scopes"] == ["events:write"]
    assert default_key["expires_at"] is None
    assert default_key["rate_limit_per_sec"] is None
    assert default_key["allowed_cidrs"] is None

    # Default key can ingest events, cannot touch endpoints.
    assert (
        await other_client.post(
            "/v1/events",
            headers=bearer(default_key["key"]),
            json={"type": "order.paid", "payload": {"id": 1}},
        )
    ).status_code == 201
    denied_ep = await other_client.get("/v1/endpoints", headers=bearer(default_key["key"]))
    assert denied_ep.status_code == 403
    assert denied_ep.json()["code"] == "insufficient_scope"

    # Populate Redis cache with another key, then expire it via PATCH and verify cache invalidated.
    soon_key = (
        await client.post(
            "/v1/api-keys",
            json={"name": "expiring", "expires_in_days": 5},
        )
    ).json()
    assert soon_key["expires_at"] is not None
    assert (
        await other_client.post(
            "/v1/events",
            headers=bearer(soon_key["key"]),
            json={"type": "order.paid", "payload": {"id": 2}},
        )
    ).status_code == 201

    # Past expiry rejected cleanly on creation/update.
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    assert (
        await client.post("/v1/api-keys", json={"name": "bad", "expires_at": past})
    ).status_code == 422

    # Tighten scopes via PATCH -> cached Redis entry invalidated immediately.
    patched = await client.patch(
        f"/v1/api-keys/{soon_key['id']}",
        json={"scopes": ["endpoints:read"]},
    )
    assert patched.status_code == 200
    assert patched.json()["scopes"] == ["endpoints:read"]
    assert (
        await other_client.post(
            "/v1/events",
            headers=bearer(soon_key["key"]),
            json={"type": "order.paid", "payload": {"id": 3}},
        )
    ).status_code == 403


async def test_api_key_short_expiry_rejects_once_expired(
    client: AsyncClient, other_client: AsyncClient
) -> None:
    await register(client, "exp@example.com", "Exp Org")
    expires_at = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
    created = (
        await client.post(
            "/v1/api-keys",
            json={"name": "short-lived", "expires_at": expires_at},
        )
    ).json()

    # Before expiry it succeeds (and populates cache with bounded TTL).
    assert (
        await other_client.post(
            "/v1/events",
            headers=bearer(created["key"]),
            json={"type": "ping", "payload": {}},
        )
    ).status_code == 201

    import asyncio

    await asyncio.sleep(2.2)

    expired = await other_client.post(
        "/v1/events",
        headers=bearer(created["key"]),
        json={"type": "ping", "payload": {}},
    )
    assert expired.status_code == 401
    assert expired.json()["code"] == "invalid_api_key"


async def test_api_key_per_key_rate_limit_overrides_global_default(
    client: AsyncClient, other_client: AsyncClient
) -> None:
    await register(client, "rl@example.com", "Rate Org")
    slow_key = (
        await client.post(
            "/v1/api-keys",
            json={"name": "tight-key", "rate_limit_per_sec": 1},
        )
    ).json()

    first = await other_client.post(
        "/v1/events",
        headers=bearer(slow_key["key"]),
        json={"type": "ping", "payload": {"n": 1}},
    )
    second = await other_client.post(
        "/v1/events",
        headers=bearer(slow_key["key"]),
        json={"type": "ping", "payload": {"n": 2}},
    )
    assert first.status_code == 201
    assert second.status_code == 429
    assert second.json()["code"] == "rate_limited"


async def test_api_key_ip_allowlist_uses_trusted_client_ip() -> None:
    app = create_app(make_settings(trusted_proxy_cidrs=["10.0.0.0/8"]))
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("198.51.100.1", 50000)),
            base_url="http://test",
        ) as admin:
            await register(admin, "cidr@example.com", "CIDR Org")
            restricted = (
                await admin.post(
                    "/v1/api-keys",
                    json={"name": "pinned", "allowed_cidrs": ["203.0.113.0/24"]},
                )
            ).json()

        # Allowed IP succeeds.
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("203.0.113.42", 50000)),
            base_url="http://test",
        ) as allowed_client:
            ok = await allowed_client.post(
                "/v1/events",
                headers=bearer(restricted["key"]),
                json={"type": "ok", "payload": {}},
            )
            assert ok.status_code == 201

        # Trusted proxy forwarding allowed IP succeeds.
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("10.1.2.3", 50000)),
            base_url="http://test",
        ) as proxied_client:
            ok_proxy = await proxied_client.post(
                "/v1/events",
                headers={
                    **bearer(restricted["key"]),
                    "X-Forwarded-For": "203.0.113.99",
                },
                json={"type": "ok", "payload": {}},
            )
            assert ok_proxy.status_code == 201

        # Disallowed IP spoofing X-Forwarded-For is blocked with 403.
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("192.0.2.5", 50000)),
            base_url="http://test",
        ) as blocked_client:
            blocked = await blocked_client.post(
                "/v1/events",
                headers={
                    **bearer(restricted["key"]),
                    "X-Forwarded-For": "203.0.113.42",
                },
                json={"type": "no", "payload": {}},
            )
            assert blocked.status_code == 403
            assert blocked.json()["code"] == "api_key_ip_not_allowed"


async def test_scoped_endpoint_management_by_api_key_and_tenant_isolation(
    client: AsyncClient, other_client: AsyncClient, session: AsyncSession
) -> None:
    org_a = (await register(client, "ep-a@example.com", "Org A"))["organizations"][0]["id"]
    org_b = (await register(other_client, "ep-b@example.com", "Org B"))["organizations"][0]["id"]

    read_only = (
        await client.post(
            "/v1/api-keys",
            json={"name": "ep-ro", "scopes": ["endpoints:read"]},
        )
    ).json()
    rw_key = (
        await client.post(
            "/v1/api-keys",
            json={"name": "ep-rw", "scopes": ["endpoints:read", "endpoints:write"]},
        )
    ).json()

    async with AsyncClient(
        transport=other_client._transport, base_url="http://test"
    ) as machine_client:
        # Read-only key cannot create/mutate endpoints.
        assert (
            await machine_client.post(
                "/v1/endpoints",
                headers=bearer(read_only["key"]),
                json={"url": "https://hooks.example.com/a"},
            )
        ).status_code == 403

        # Read-write key can create, inspect, pause, resume, rotate, test, and delete endpoints.
        created = await machine_client.post(
            "/v1/endpoints",
            headers=bearer(rw_key["key"]),
            json={"url": "https://hooks.example.com/api-managed"},
        )
        assert created.status_code == 201
        ep_id = created.json()["id"]

        listed = await machine_client.get("/v1/endpoints", headers=bearer(rw_key["key"]))
        assert [ep["id"] for ep in listed.json()] == [ep_id]

        assert (
            await machine_client.patch(
                f"/v1/endpoints/{ep_id}",
                headers=bearer(rw_key["key"]),
                json={"description": "patched-by-key"},
            )
        ).status_code == 200
        assert (
            await machine_client.get("/v1/endpoints/health", headers=bearer(read_only["key"]))
        ).status_code == 200
        assert (
            await machine_client.post(f"/v1/endpoints/{ep_id}/pause", headers=bearer(rw_key["key"]))
        ).status_code == 200
        assert (
            await machine_client.post(
                f"/v1/endpoints/{ep_id}/resume", headers=bearer(rw_key["key"])
            )
        ).status_code == 200
        assert (
            await machine_client.post(
                f"/v1/endpoints/{ep_id}/rotate-secret", headers=bearer(rw_key["key"])
            )
        ).status_code == 200
        assert (
            await machine_client.post(f"/v1/endpoints/{ep_id}/test", headers=bearer(rw_key["key"]))
        ).status_code == 202

        # Mismatched X-Org-ID cannot access another tenant's endpoints.
        cross_tenant = await machine_client.get(
            "/v1/endpoints", headers={**bearer(rw_key["key"]), "X-Org-ID": org_b}
        )
        assert cross_tenant.status_code == 404

        assert (
            await machine_client.delete(f"/v1/endpoints/{ep_id}", headers=bearer(rw_key["key"]))
        ).status_code == 204

    # Audit log attributes API-key endpoint writes accurately with actor_user_id=None.
    rows = (
        await session.execute(
            select(AuditLog.action, AuditLog.actor_user_id, AuditLog.details).where(
                AuditLog.org_id == org_a, AuditLog.target_type == "endpoint"
            )
        )
    ).all()
    assert len(rows) == 6
    assert all(
        actor is None and details.get("api_key_id") == rw_key["id"] for _, actor, details in rows
    )
