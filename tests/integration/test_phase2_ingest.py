"""Phase 2 tests: per-key/per-org rate limits, queued-delivery cap, and batch ingestion."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.db.models import Delivery, Event
from relay.main import create_app
from tests.conftest import SPANS, make_settings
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


async def test_batch_ingest_query_count_is_constant_regardless_of_batch_size_and_fanout(
    session: AsyncSession,
) -> None:
    app = create_app(
        make_settings(
            api_key_cache_ttl_seconds=60,
            ingest_org_rate_limit_per_sec=100_000,
            ingest_key_rate_limit_per_sec=100_000,
            max_queued_deliveries_per_org=100_000,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        key = await create_api_key(client)
        await create_endpoint(client, url="https://hooks.example.com/1", event_types=["order.*"])
        await create_endpoint(client, url="https://hooks.example.com/2", event_types=[])
        await create_endpoint(client, url="https://hooks.example.com/3", event_types=["invoice.*"])
        paused_ep = await create_endpoint(
            client, url="https://hooks.example.com/4", event_types=["order.paid"]
        )
        assert (await client.post(f"/v1/endpoints/{paused_ep['id']}/pause")).status_code == 200
        deleted_ep = await create_endpoint(
            client, url="https://hooks.example.com/5", event_types=["order.*"]
        )
        assert (await client.delete(f"/v1/endpoints/{deleted_ep['id']}")).status_code == 204

        # Warm up Redis API-key and plan-limit caches.
        warm = await client.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"w": 0}},
            headers=bearer(key),
        )
        assert warm.status_code == 201

        statements: list[str] = []

        def _record_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            statements.append(statement)

        sync_engine = app.state.engine.sync_engine
        event.listen(sync_engine, "before_cursor_execute", _record_sql)
        try:
            r10 = await client.post(
                "/v1/events/batch",
                json={"items": [{"type": "order.paid", "payload": {"i": i}} for i in range(10)]},
                headers=bearer(key),
            )
            q_10 = list(statements)
            statements.clear()

            r50 = await client.post(
                "/v1/events/batch",
                json={"items": [{"type": "order.paid", "payload": {"i": i}} for i in range(50)]},
                headers=bearer(key),
            )
            q_50 = list(statements)
        finally:
            event.remove(sync_engine, "before_cursor_execute", _record_sql)

    assert r10.status_code == r50.status_code == 200
    assert r10.json()["created"] == 10
    assert r50.json()["created"] == 50
    assert len(q_10) <= 6
    assert len(q_50) <= 6
    assert len(q_50) == len(q_10)
    assert not any("SAVEPOINT" in sql for sql in q_50)
    # 2 matching active + 1 matching paused = 3 deliveries per event.
    assert all(item["event"]["deliveries"] == 3 for item in r50.json()["results"])
    assert await session.scalar(select(func.count()).select_from(Event)) == 61
    assert await session.scalar(select(func.count()).select_from(Delivery)) == 61 * 3


async def test_batch_ingest_same_batch_duplicates_conflict_and_concurrent_reversed_keys(
    session: AsyncSession,
) -> None:
    app = create_app(
        make_settings(
            ingest_org_rate_limit_per_sec=100_000,
            ingest_key_rate_limit_per_sec=100_000,
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        await register(client)
        key = await create_api_key(client)
        await create_endpoint(client)

        seeded = await client.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"seed": True}},
            headers=bearer(key) | {"Idempotency-Key": "k-db"},
        )
        assert seeded.status_code == 201
        seed_id = seeded.json()["id"]

        res = await client.post(
            "/v1/events/batch",
            json={
                "items": [
                    {"type": "order.paid", "payload": {"v": 1}, "idempotency_key": "k-dup"},
                    {"type": "order.paid", "payload": {"v": 2}, "idempotency_key": "k-dup"},
                    {"type": "order.paid", "payload": {"v": 1}, "idempotency_key": "k-dup"},
                    {"type": "order.paid", "payload": {"seed": False}, "idempotency_key": "k-db"},
                    {"type": "order.paid", "payload": {"seed": True}, "idempotency_key": "k-db"},
                ]
            },
            headers=bearer(key),
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert (body["created"], body["replayed"], body["failed"]) == (1, 2, 2)
        items = body["results"]
        assert [item["status_code"] for item in items] == [201, 409, 200, 409, 200]
        assert items[1]["error"]["code"] == "idempotency_key_reused"
        assert items[1]["error"]["details"]["event_id"] == items[0]["event"]["id"]
        assert items[2]["event"]["id"] == items[0]["event"]["id"]
        assert items[3]["error"]["code"] == "idempotency_key_reused"
        assert items[3]["error"]["details"]["event_id"] == seed_id
        assert items[4]["event"]["id"] == seed_id

        # Concurrent multi-key batches in opposite key order must never deadlock.
        forward = {
            "items": [
                {"type": "order.paid", "payload": {"k": k}, "idempotency_key": f"r-{k}"}
                for k in ("1", "2", "3")
            ]
        }
        reversed_order = {"items": list(reversed(forward["items"]))}
        concurrent = await asyncio.gather(
            *(
                client.post(
                    "/v1/events/batch",
                    json=forward if i % 2 == 0 else reversed_order,
                    headers=bearer(key),
                )
                for i in range(6)
            )
        )
        assert all(r.status_code == 200 for r in concurrent)

    assert await session.scalar(select(func.count()).select_from(Event)) == 5


async def test_batch_ingest_near_cap_partial_cutoff_raw_deliver_at_and_traceparent(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings(max_queued_deliveries_per_org=3))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client_b,
    ):
        await register(client_a, "cap-a@example.com", "Cap A")
        key_a = await create_api_key(client_a)
        await create_endpoint(client_a)

        await register(client_b, "cap-b@example.com", "Cap B")
        key_b = await create_api_key(client_b)
        await create_endpoint(client_b)

        seed = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 0}},
            headers=bearer(key_a) | {"Idempotency-Key": "k-seed"},
        )
        second = await client_a.post(
            "/v1/events",
            json={"type": "order.paid", "payload": {"n": 1}},
            headers=bearer(key_a),
        )
        assert seed.status_code == second.status_code == 201

        future = (datetime.now(UTC) + timedelta(minutes=15)).replace(microsecond=0)
        SPANS.clear()
        batch_a = await client_a.post(
            "/v1/events/batch",
            json={
                "items": [
                    {
                        "type": "order.paid",
                        "payload": {"n": 0},
                        "idempotency_key": "k-seed",
                    },
                    {
                        "type": "order.paid",
                        "raw_payload": '{"raw":true}',
                        "deliver_at": future.isoformat(),
                    },
                    {"type": "order.paid", "payload": {"n": 99}},
                ]
            },
            headers=bearer(key_a),
        )
        batch_b = await client_b.post(
            "/v1/events/batch",
            json={"items": [{"type": "order.paid", "payload": {"other": 1}}]},
            headers=bearer(key_b),
        )

    assert batch_a.status_code == 200, batch_a.text
    body = batch_a.json()
    assert (body["created"], body["replayed"], body["failed"]) == (1, 1, 1)
    assert [r["status_code"] for r in body["results"]] == [200, 201, 429]
    assert body["results"][2]["error"]["code"] == "queue_limit_exceeded"
    assert batch_b.status_code == 200
    assert batch_b.json()["created"] == 1

    created_id = uuid.UUID(body["results"][1]["event"]["id"])
    stored_ev = await session.get(Event, created_id)
    assert stored_ev is not None
    assert stored_ev.raw_payload == '{"raw":true}'
    assert stored_ev.deliver_at == future
    assert stored_ev.traceparent is not None
    assert stored_ev.traceparent.startswith("00-")
    batch_spans = [s for s in SPANS.get_finished_spans() if s.name == "POST /v1/events/batch"]
    assert batch_spans
    assert stored_ev.traceparent.split("-")[1] == f"{batch_spans[0].context.trace_id:032x}"
    stored_deliv = await session.scalar(select(Delivery).where(Delivery.event_id == stored_ev.id))
    assert stored_deliv is not None
    assert stored_deliv.next_attempt_at >= future
    assert await session.scalar(select(func.count()).select_from(Event)) == 4
