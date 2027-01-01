import base64
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from relay.collector import create_collector_app
from relay.core.config import DEV_ENCRYPTION_KEY, Settings
from relay.core.crypto import SecretBox
from relay.db.models import EndpointSecret
from relay.db.session import create_session_factory
from relay.main import create_app
from relay.services import endpoints as endpoint_service
from relay.services.reencrypt import reencrypt_endpoint_secrets
from tests.conftest import make_settings
from tests.integration.helpers import PASSWORD, create_endpoint, register

pytestmark = pytest.mark.integration

KEY_K2 = base64.b64encode(b"2" * 32).decode()
KEY_K3 = base64.b64encode(b"3" * 32).decode()


async def test_reencrypt_endpoint_secrets_is_resumable_and_idempotent(
    client: AsyncClient,
    session: AsyncSession,
    engine: AsyncEngine,
) -> None:
    sessions = create_session_factory(engine)
    await register(client)
    secrets_by_endpoint: dict[uuid.UUID, str] = {}
    for idx in range(5):
        ep = await create_endpoint(client, description=f"ep-{idx}")
        secrets_by_endpoint[uuid.UUID(ep["id"])] = ep["secret"]

    stored_before = list(await session.scalars(select(EndpointSecret.secret_encrypted)))
    assert all(token.startswith("v1:") for token in stored_before)

    box_k2 = SecretBox(KEY_K2, primary_key_id="k2", keys={"v1": DEV_ENCRYPTION_KEY, "k2": KEY_K2})

    # Dry run must inspect and count without modifying stored ciphertexts.
    dry = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2, dry_run=True)
    assert dry.dry_run is True
    assert dry.reencrypted == 5
    session.expire_all()
    assert all(
        token.startswith("v1:")
        for token in await session.scalars(select(EndpointSecret.secret_encrypted))
    )

    # First partial run: stops after 1 batch of 2 rows and reports last_id.
    part1 = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2, max_batches=1)
    assert part1.reencrypted == 2
    assert part1.last_id is not None

    # Resuming explicitly with after_id completes the next batch.
    part2 = await reencrypt_endpoint_secrets(
        sessions, box_k2, batch_size=2, after_id=uuid.UUID(part1.last_id), max_batches=1
    )
    assert part2.reencrypted == 2

    # Resuming without after_id automatically skips already-reencrypted v2:k2 rows.
    remainder = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2)
    assert remainder.reencrypted == 1

    # Re-running is a complete no-op and all endpoint secrets decrypt identically.
    noop = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2)
    assert noop.scanned == 0
    assert noop.reencrypted == 0

    session.expire_all()
    now = datetime.now(UTC)
    for ep_id, plaintext in secrets_by_endpoint.items():
        active = await endpoint_service.active_secrets(session, ep_id, box_k2, now=now)
        assert active == [plaintext]

    stored_k2 = list(await session.scalars(select(EndpointSecret.secret_encrypted)))
    assert all(token.startswith("v2:k2:") for token in stored_k2)

    # Rotate from k2 -> k3 cleanly while omitting legacy DEV_ENCRYPTION_KEY.
    box_k3 = SecretBox(keys={"k2": KEY_K2, "k3": KEY_K3}, primary_key_id="k3")
    report_k3 = await reencrypt_endpoint_secrets(sessions, box_k3, batch_size=3)
    assert report_k3.reencrypted == 5
    session.expire_all()
    for ep_id, plaintext in secrets_by_endpoint.items():
        assert await endpoint_service.active_secrets(session, ep_id, box_k3, now=now) == [plaintext]


async def test_cors_enforces_allowed_origins() -> None:
    app = create_app(make_settings(allowed_origins=["https://app.example.com"]))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        ok_preflight = await client.options(
            "/v1/auth/login",
            headers={
                "Origin": "https://app.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Authorization,Content-Type",
            },
        )
        bad_preflight = await client.options(
            "/v1/auth/login",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        ok_get = await client.get("/healthz", headers={"Origin": "https://app.example.com"})
        bad_get = await client.get("/healthz", headers={"Origin": "https://evil.example"})

    assert ok_preflight.status_code == 200
    assert ok_preflight.headers["access-control-allow-origin"] == "https://app.example.com"
    assert ok_preflight.headers["access-control-allow-credentials"] == "true"
    assert bad_preflight.status_code == 400
    assert "access-control-allow-origin" not in bad_preflight.headers
    assert ok_get.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-origin" not in bad_get.headers

    with pytest.raises(ValidationError, match="RELAY_ALLOWED_ORIGINS"):
        Settings.model_validate({"allowed_origins": ["*"]})


async def test_trusted_proxy_middleware_peels_only_configured_cidrs() -> None:
    app = create_app(
        make_settings(
            trusted_proxy_cidrs=["10.0.0.0/8", "127.0.0.1/32"],
            registrations_per_hour=100,
        )
    )

    @app.get("/_test/whoami")
    async def whoami(request: Request) -> dict[str, str]:
        return {
            "client": request.client.host if request.client else "",
            "scheme": request.url.scheme,
        }

    # Untrusted peer spoofing X-Forwarded-For / X-Forwarded-Proto must be ignored.
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("198.51.100.25", 44444)),
        base_url="http://test",
    ) as untrusted:
        spoofed = await untrusted.get(
            "/_test/whoami",
            headers={"X-Forwarded-For": "203.0.113.99", "X-Forwarded-Proto": "https"},
        )
        assert spoofed.json() == {"client": "198.51.100.25", "scheme": "http"}

    # Trusted proxy chain peels trusted proxy hops right-to-left to the real client.
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("10.1.2.3", 44444)),
        base_url="http://test",
    ) as trusted:
        forwarded = await trusted.get(
            "/_test/whoami",
            headers={
                "X-Forwarded-For": "1.1.1.1, 203.0.113.50, 127.0.0.1",
                "X-Forwarded-Proto": "https",
            },
        )
        assert forwarded.json() == {"client": "203.0.113.50", "scheme": "https"}

    # Rate limit spoofing from untrusted peer cannot bypass per-IP quota.
    limited_app = create_app(
        make_settings(trusted_proxy_cidrs=["127.0.0.1/32"], registrations_per_hour=1)
    )
    async with (
        limited_app.router.lifespan_context(limited_app),
        AsyncClient(
            transport=ASGITransport(app=limited_app, client=("198.51.100.77", 50000)),
            base_url="http://test",
        ) as c,
    ):
        r1 = await c.post(
            "/v1/auth/register",
            json={"email": "u1@example.com", "password": PASSWORD, "organization_name": "O1"},
            headers={"X-Forwarded-For": "203.0.113.1"},
        )
        r2 = await c.post(
            "/v1/auth/register",
            json={"email": "u2@example.com", "password": PASSWORD, "organization_name": "O2"},
            headers={"X-Forwarded-For": "203.0.113.2"},
        )
        assert r1.status_code == 201
        assert r2.status_code == 429

    with pytest.raises(ValidationError, match="RELAY_TRUSTED_PROXY_CIDRS"):
        Settings.model_validate({"trusted_proxy_cidrs": ["0.0.0.0/0"]})


async def test_docs_openapi_and_metrics_are_disabled_or_protected_in_production() -> None:
    prod_default = create_app(
        make_settings(
            environment="production",
            jwt_secret="x" * 40,
            encryption_key=KEY_K2,
        )
    )
    async with (
        prod_default.router.lifespan_context(prod_default),
        AsyncClient(transport=ASGITransport(app=prod_default), base_url="https://test") as client,
    ):
        for path in ("/docs", "/redoc", "/openapi.json", "/metrics"):
            assert (await client.get(path)).status_code == 404
        assert (await client.get("/healthz")).status_code == 200

    prod_bearer = create_app(
        make_settings(
            environment="production",
            jwt_secret="x" * 40,
            encryption_key=KEY_K2,
            metrics_auth_token="prom-scrape-secret-token",  # noqa: S106 - test fixture
        )
    )
    async with (
        prod_bearer.router.lifespan_context(prod_bearer),
        AsyncClient(transport=ASGITransport(app=prod_bearer), base_url="https://test") as client,
    ):
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404
        unauth = await client.get("/metrics")
        bad = await client.get("/metrics", headers={"Authorization": "Bearer wrong"})
        ok = await client.get(
            "/metrics", headers={"Authorization": "Bearer prom-scrape-secret-token"}
        )
        assert unauth.status_code == 401
        assert bad.status_code == 401
        assert ok.status_code == 200
        assert "relay_events_ingested_total" in ok.text


async def test_production_metrics_fail_closed_across_cidr_spoofing_and_collector() -> None:
    prod_cidr_and_token = create_app(
        make_settings(
            environment="production",
            jwt_secret="x" * 40,
            encryption_key=KEY_K2,
            metrics_auth_token="prom-scrape-secret-token",  # noqa: S106 - test fixture
            metrics_allow_cidrs=["10.20.0.0/16"],
            trusted_proxy_cidrs=["127.0.0.1/32"],
        )
    )
    async with (
        prod_cidr_and_token.router.lifespan_context(prod_cidr_and_token),
        AsyncClient(
            transport=ASGITransport(app=prod_cidr_and_token, client=("203.0.113.9", 12345)),
            base_url="https://test",
        ) as untrusted,
    ):
        # Spoofed X-Forwarded-For from an untrusted peer cannot satisfy CIDR allowlist.
        spoofed = await untrusted.get(
            "/metrics",
            headers={
                "Authorization": "Bearer prom-scrape-secret-token",
                "X-Forwarded-For": "10.20.0.5",
            },
        )
        assert spoofed.status_code == 404

    prod_collector = create_collector_app(
        make_settings(
            environment="production",
            jwt_secret="x" * 40,
            encryption_key=KEY_K2,
            collector_cache_seconds=0,
        )
    )
    async with (
        prod_collector.router.lifespan_context(prod_collector),
        AsyncClient(
            transport=ASGITransport(app=prod_collector),
            base_url="https://collector",
        ) as collector_client,
    ):
        assert (await collector_client.get("/metrics")).status_code == 404

    prod_collector_authed = create_collector_app(
        make_settings(
            environment="production",
            jwt_secret="x" * 40,
            encryption_key=KEY_K2,
            metrics_auth_token="prom-scrape-secret-token",  # noqa: S106 - test fixture
            metrics_allow_cidrs=["10.20.0.0/16"],
            trusted_proxy_cidrs=["127.0.0.1/32"],
            collector_cache_seconds=0,
        )
    )
    async with (
        prod_collector_authed.router.lifespan_context(prod_collector_authed),
        AsyncClient(
            transport=ASGITransport(app=prod_collector_authed, client=("127.0.0.1", 12345)),
            base_url="https://collector",
        ) as collector_client,
    ):
        # Trusted proxy header identifies scraper in allowed CIDR, but bearer is still required.
        assert (
            await collector_client.get("/metrics", headers={"X-Forwarded-For": "10.20.0.7"})
        ).status_code == 401
        ok = await collector_client.get(
            "/metrics",
            headers={
                "X-Forwarded-For": "10.20.0.7",
                "Authorization": "Bearer prom-scrape-secret-token",
            },
        )
        assert ok.status_code == 200
        assert "relay_collector_up" in ok.text
