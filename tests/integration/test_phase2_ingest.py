"""Phase 2 tests: per-key/per-org rate limits, queued-delivery cap, and batch ingestion."""

import asyncio
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.db.models import Delivery, Event
from relay.main import create_app
from tests.conftest import make_settings
from tests.integration.helpers import bearer, create_api_key, create_endpoint, register

pytestmark = pytest.mark.integration


def _ingested_total() -> float:
    return REGISTRY.get_sample_value("relay_events_ingested_total") or 0.0


# ------------------------------------------------------------ ingest rate limit
async def test_per_key_rate_limit_blocks_excess_without_draining_other_keys_in_org() -> None:
    app = create_app(
        make_settings(
            ingest_key_rate_limit_per_sec=2.0,
            ingest_org_rate_limit_per_sec=3.0,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        key_a = await create_api_key(client, "key-a")
        key_b = await create_api_key(client, "key-b")

        r1 = await client.post(
            "/v1/events", json={"type": "a.ev", "payload": {}}, headers=bearer(key_a)
        )
        r2 = await client.post(
            "/v1/events", json={"type": "a.ev", "payload": {}}, headers=bearer(key_a)
        )
        # Key A's 3rd request hits per-key limit (2/s) and must not spend Org's 3rd token.
        r3 = await client.post(
            "/v1/events", json={"type": "a.ev", "payload": {}}, headers=bearer(key_a)
        )
        # Key B in the same org still gets the 3rd org token.
        rb = await client.post(
            "/v1/events", json={"type": "a.ev", "payload": {}}, headers=bearer(key_b)
        )

    assert r1.status_code == r2.status_code == 201
    assert r3.status_code == 429
    assert r3.json()["code"] == "rate_limited"
    assert r3.json()["details"]["scope"] == "api_key"
    assert int(r3.headers["Retry-After"]) >= 1
    assert rb.status_code == 201


async def test_per_org_rate_limit_is_shared_across_keys_and_isolated_across_orgs() -> None:
    app = create_app(
        make_settings(
            ingest_key_rate_limit_per_sec=10.0,
            ingest_org_rate_limit_per_sec=2.0,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_b,
    ):
        await register(client_a, "a@example.com", "Org A")
        key_a1 = await create_api_key(client_a, "k1")
        key_a2 = await create_api_key(client_a, "k2")

        await register(client_b, "b@example.com", "Org B")
        key_b = await create_api_key(client_b, "kb")

        assert (
            await client_a.post(
                "/v1/events", json={"type": "x.y", "payload": {}}, headers=bearer(key_a1)
            )
        ).status_code == 201
        assert (
            await client_a.post(
                "/v1/events", json={"type": "x.y", "payload": {}}, headers=bearer(key_a2)
            )
        ).status_code == 201
        blocked = await client_a.post(
            "/v1/events", json={"type": "x.y", "payload": {}}, headers=bearer(key_a2)
        )
        # Org B is untouched by Org A hitting its limit.
        org_b_ok = await client_b.post(
            "/v1/events", json={"type": "x.y", "payload": {}}, headers=bearer(key_b)
        )

    assert blocked.status_code == 429
    assert blocked.json()["details"]["scope"] == "organization"
    assert org_b_ok.status_code == 201


async def test_ingest_rate_limits_fail_open_when_redis_is_unavailable() -> None:
    app = create_app(
        make_settings(
            redis_url="redis://127.0.0.1:1/0",
            ingest_key_rate_limit_per_sec=1.0,
            ingest_org_rate_limit_per_sec=1.0,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        key = await create_api_key(client)
        statuses = [
            (
                await client.post(
                    "/v1/events", json={"type": "x.y", "payload": {"i": i}}, headers=bearer(key)
                )
            ).status_code
            for i in range(3)
        ]

    assert statuses == [201, 201, 201]


# ------------------------------------------------------------ queued delivery cap
async def test_queued_delivery_cap_blocks_new_events_but_allows_replays_and_other_orgs(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings(max_queued_deliveries_per_org=2))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_b,
    ):
        await register(client_a, "a@example.com", "Org A")
        key_a = await create_api_key(client_a)
        await create_endpoint(client_a)

        await register(client_b, "b@example.com", "Org B")
        key_b = await create_api_key(client_b)
        await create_endpoint(client_b)

        first = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 1}},
            headers=bearer(key_a) | {"Idempotency-Key": "k1"},
        )
        second = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 2}},
            headers=bearer(key_a),
        )
        # 3rd event exceeds cap=2.
        capped = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 3}},
            headers=bearer(key_a),
        )
        # Idempotent replay still succeeds when queue is full.
        replayed = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 1}},
            headers=bearer(key_a) | {"Idempotency-Key": "k1"},
        )
        # Org B has its own quota.
        org_b = await client_b.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 1}},
            headers=bearer(key_b),
        )

    assert first.status_code == second.status_code == 201
    assert capped.status_code == 429
    assert capped.json()["code"] == "queue_limit_exceeded"
    assert replayed.status_code == 200
    assert replayed.headers["Idempotent-Replayed"] == "true"
    assert org_b.status_code == 201
    assert await session.scalar(select(func.count()).select_from(Event)) == 3
    assert await session.scalar(select(func.count()).select_from(Delivery)) == 3


# ----------------------------------------------------------- POST /v1/events/batch
async def test_batch_ingest_handles_partial_failures_idempotency_and_replays(
    client: AsyncClient, other_client: AsyncClient, session: AsyncSession
) -> None:
    await register(client)
    key = await create_api_key(client)
    await create_endpoint(client)

    # Pre-seed an event with key "existing-k" so we can test cross-request replay & 409 conflict.
    seed = await other_client.post(
        "/v1/events",
        json={"type": "order.paid", "payload": {"n": 0}},
        headers=bearer(key) | {"Idempotency-Key": "existing-k"},
    )
    assert seed.status_code == 201
    before_metric = _ingested_total()

    batch_payload: dict[str, Any] = {
        "items": [
            {"type": "order.paid", "payload": {"n": 1}, "idempotency_key": "batch-k1"},
            {"type": "order.paid", "payload": {"bad": "a\x00b"}},  # invalid NUL -> 422
            {"type": "order.paid", "payload": {"n": 1}, "idempotency_key": "batch-k1"},  # replay
            {"type": "order.paid", "payload": {"n": 999}, "idempotency_key": "existing-k"},  # 409
            {"type": "order.paid", "payload": {"n": 0}, "idempotency_key": "existing-k"},  # replay
            {"type": "user.created", "payload": {"u": 2}},  # created
        ]
    }
    resp = await other_client.post("/v1/events/batch", json=batch_payload, headers=bearer(key))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["created"], body["replayed"], body["failed"]) == (2, 2, 2)
    results = body["results"]
    assert [r["outcome"] for r in results] == [
        "created",
        "error",
        "replayed",
        "error",
        "replayed",
        "created",
    ]
    assert [r["status_code"] for r in results] == [201, 422, 200, 409, 200, 201]
    assert results[2]["event"]["id"] == results[0]["event"]["id"]
    assert results[4]["event"]["id"] == seed.json()["id"]
    assert results[1]["error"]["code"] == "validation_error"
    assert results[3]["error"]["code"] == "idempotency_key_reused"
    assert _ingested_total() - before_metric == 2
    assert await session.scalar(select(func.count()).select_from(Event)) == 3
    assert await session.scalar(select(func.count()).select_from(Delivery)) == 3


async def test_batch_ingest_enforces_max_items_and_concurrent_idempotency(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings(max_batch_events=3, max_queued_deliveries_per_org=4))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        key = await create_api_key(client)
        await create_endpoint(client)

        too_many = await client.post(
            "/v1/events/batch",
            json={"items": [{"type": "a.b", "payload": {}} for _ in range(4)]},
            headers=bearer(key),
        )
        assert too_many.status_code == 422
        assert too_many.json()["code"] == "batch_too_large"

        empty = await client.post("/v1/events/batch", json={"items": []}, headers=bearer(key))
        assert empty.status_code == 422

        # Concurrent batches with the same key: only 1 event created, rest replayed.
        shared = {"items": [{"type": "order.paid", "payload": {"x": 1}, "idempotency_key": "c1"}]}
        responses = await asyncio.gather(
            *(client.post("/v1/events/batch", json=shared, headers=bearer(key)) for _ in range(5))
        )

    assert all(r.status_code == 200 for r in responses)
    outcomes = [r.json()["results"][0]["outcome"] for r in responses]
    assert outcomes.count("created") == 1
    assert outcomes.count("replayed") == 4
    assert await session.scalar(select(func.count()).select_from(Event)) == 1
