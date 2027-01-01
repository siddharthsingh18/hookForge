"""Phase 4 tests: auto-disable, soft delete, custom headers, raw payload, wildcards, deliver_at."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from relay.core.config import DEV_ENCRYPTION_KEY
from relay.core.crypto import SecretBox
from relay.db.models import Attempt, Delivery, EmailOutbox, Endpoint, EndpointSecret
from relay.domain.backoff import ScheduleBackoff
from relay.domain.circuit_breaker import BreakerConfig, CircuitBreaker
from relay.domain.enums import BreakerState, DeliveryStatus, EndpointStatus
from relay.domain.rate_limit import BucketState, RateDecision
from relay.domain.signing import Verifier
from relay.domain.ssrf import AddressPolicy
from relay.main import create_app
from relay.worker.claim import claim_due
from relay.worker.deliver import DeliveryProcessor
from relay.worker.sender import Sender
from tests.conftest import make_settings
from tests.integration.fake_receiver import FakeReceiver, Reply
from tests.integration.helpers import bearer, create_api_key, create_endpoint, register

pytestmark = pytest.mark.integration


class _AlwaysAllowLimiter:
    async def acquire(
        self, key: str, *, rate: float, capacity: float, cost: float = 1.0
    ) -> RateDecision:
        return RateDecision(True, BucketState(capacity, 0.0), 0.0)


async def _public_dns(host: str, port: int) -> list[str]:
    return ["127.0.0.1"]


async def test_auto_disable_on_410_gone_and_re_enable(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    app = create_app(make_settings(endpoints_allow_private_networks=True))
    receiver = FakeReceiver()
    receiver.default = Reply(status=410, body=b"gone")
    await receiver.start()
    sender = Sender(connect_timeout=2, total_timeout=5, snippet_bytes=512)
    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            await register(client, "410@example.com", "Gone Org")
            key = await create_api_key(client)
            endpoint = await create_endpoint(client, url=receiver.url())
            ep_id = uuid.UUID(endpoint["id"])

            await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "order.paid", "payload": {"id": 1}},
            )
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            processor = DeliveryProcessor(
                sessions=sessions,
                sender=sender,
                resolver=_public_dns,
                address_policy=AddressPolicy(allow_private_networks=True),
                require_https=False,
                secret_box=SecretBox(DEV_ENCRYPTION_KEY),
                backoff=ScheduleBackoff([0, 30]),
                breaker=CircuitBreaker(BreakerConfig(failure_threshold=5)),
                rate_limiter=_AlwaysAllowLimiter(),
                worker_id="w-410",
                trusted_url_prefix=receiver.url("/"),
            )
            claimed = await claim_due(sessions, worker_id="w-410", limit=10, lock_seconds=30)
            assert len(claimed) == 1
            await processor.process(claimed[0])

            session.expire_all()
            ep_row = await session.get_one(Endpoint, ep_id)
            deliv = await session.get_one(Delivery, claimed[0])
            assert ep_row.status == EndpointStatus.DISABLED
            assert ep_row.disabled_reason == "http_410_gone"
            assert ep_row.disabled_at is not None
            assert deliv.status == DeliveryStatus.DEAD

            # New events do not queue while disabled.
            second_ev = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "order.paid", "payload": {"id": 2}},
            )
            assert second_ev.json()["deliveries"] == 0

            alerts = list(
                await session.scalars(
                    select(EmailOutbox.kind).where(EmailOutbox.kind == "endpoint.disabled")
                )
            )
            assert alerts == ["endpoint.disabled"]

            # Re-enable endpoint via /enable, then receiver returns 200.
            receiver.default = Reply(status=200, body=b"back")
            enabled = await client.post(f"/v1/endpoints/{ep_id}/enable")
            assert enabled.status_code == 200
            assert enabled.json()["status"] == "active"
            assert enabled.json()["disabled_at"] is None
            assert enabled.json()["disabled_reason"] is None

            third_ev = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "order.paid", "payload": {"id": 3}},
            )
            assert third_ev.json()["deliveries"] == 1
            claimed_after = await claim_due(sessions, worker_id="w-410", limit=10, lock_seconds=30)
            assert len(claimed_after) == 1
            await processor.process(claimed_after[0])
            session.expire_all()
            assert (await session.get_one(Delivery, claimed_after[0])).status == (
                DeliveryStatus.SUCCEEDED
            )
    finally:
        await sender.aclose()
        await receiver.stop()


async def test_auto_disable_on_prolonged_failure(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    app = create_app(make_settings(endpoints_allow_private_networks=True))
    receiver = FakeReceiver()
    receiver.default = Reply(status=500, body=b"err")
    await receiver.start()
    sender = Sender(connect_timeout=2, total_timeout=5, snippet_bytes=512)
    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            await register(client, "prolonged@example.com", "Prolonged Org")
            key = await create_api_key(client)
            endpoint = await create_endpoint(client, url=receiver.url())
            ep_id = uuid.UUID(endpoint["id"])
            t0 = datetime(2027, 1, 1, 10, 0, tzinfo=UTC)
            now_box = [t0]
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            processor = DeliveryProcessor(
                sessions=sessions,
                sender=sender,
                resolver=_public_dns,
                address_policy=AddressPolicy(allow_private_networks=True),
                require_https=False,
                secret_box=SecretBox(DEV_ENCRYPTION_KEY),
                backoff=ScheduleBackoff([0, 0, 0]),
                breaker=CircuitBreaker(
                    BreakerConfig(failure_threshold=2, cooldown=timedelta(seconds=5))
                ),
                rate_limiter=_AlwaysAllowLimiter(),
                worker_id="w-prolong",
                trusted_url_prefix=receiver.url("/"),
                clock=lambda: now_box[0],
                auto_disable_hours=24.0,
            )

            # Two failures open breaker and set first_failed_at = t0.
            for n in range(2):
                await client.post(
                    "/v1/events",
                    headers=bearer(key),
                    json={"type": "x.fail", "payload": {"n": n}},
                )
                claimed = await claim_due(
                    sessions, worker_id="w-prolong", limit=10, lock_seconds=30
                )
                for did in claimed:
                    await processor.process(did)

            session.expire_all()
            ep = await session.get_one(Endpoint, ep_id)
            assert ep.breaker_state == BreakerState.OPEN
            assert ep.status == EndpointStatus.ACTIVE
            assert ep.first_failed_at == t0

            # Advance clock past 24 hours; cooldown passed -> next failure auto-disables endpoint.
            now_box[0] = t0 + timedelta(hours=25)
            await client.post(
                "/v1/events", headers=bearer(key), json={"type": "x.fail", "payload": {"n": 99}}
            )
            await session.execute(
                text("UPDATE endpoints SET breaker_opened_at = now() - interval '120 seconds'")
            )
            await session.commit()
            claimed = await claim_due(sessions, worker_id="w-prolong", limit=10, lock_seconds=30)
            assert len(claimed) == 1
            await processor.process(claimed[0])

            session.expire_all()
            ep = await session.get_one(Endpoint, ep_id)
            assert ep.status == EndpointStatus.DISABLED
            assert ep.disabled_reason == "prolonged_failure"
    finally:
        await sender.aclose()
        await receiver.stop()


async def test_soft_delete_endpoint_preserves_deliveries_attempts_and_blocks_replay(
    client: AsyncClient, session: AsyncSession
) -> None:
    body = await register(client, "softdel@example.com", "SoftDel Org")
    org_id = uuid.UUID(body["organizations"][0]["id"])
    key = await create_api_key(client)
    endpoint = await create_endpoint(client, url="https://hooks.example.com/soft")
    ep_id = uuid.UUID(endpoint["id"])

    await client.post(
        "/v1/events", headers=bearer(key), json={"type": "order.paid", "payload": {"k": 1}}
    )
    delivery = await session.scalar(select(Delivery).where(Delivery.endpoint_id == ep_id))
    assert delivery is not None
    delivery.status = DeliveryStatus.SUCCEEDED
    session.add(
        Attempt(
            org_id=org_id,
            delivery_id=delivery.id,
            attempt_number=1,
            duration_ms=15,
            status_code=200,
        )
    )
    await session.commit()

    # Delete endpoint -> soft deleted, secrets wiped, hidden from /v1/endpoints.
    deleted = await client.delete(f"/v1/endpoints/{ep_id}")
    assert deleted.status_code == 204
    assert (await client.get(f"/v1/endpoints/{ep_id}")).status_code == 404
    assert (await client.get("/v1/endpoints")).json() == []
    assert list(await session.scalars(select(EndpointSecret))) == []

    # Delivery & attempt history survive intact!
    listed = (await client.get("/v1/deliveries")).json()["items"]
    assert len(listed) == 1
    assert listed[0]["endpoint_id"] == str(ep_id)
    assert listed[0]["endpoint_url"] == "https://hooks.example.com/soft"

    detail = (await client.get(f"/v1/deliveries/{delivery.id}")).json()
    assert len(detail["attempt_log"]) == 1
    assert detail["attempt_log"][0]["status_code"] == 200

    # Overview stats retain historical deliveries/attempts.
    overview = (await client.get("/v1/stats/overview")).json()
    assert overview["attempts"] == 1
    assert overview["deliveries_by_status"]["succeeded"] == 1

    # Replay refuses deliveries belonging to a deleted endpoint.
    replay = await client.post(f"/v1/deliveries/{delivery.id}/replay")
    assert replay.status_code == 409
    assert replay.json()["code"] == "endpoint_deleted"

    assert (await client.post("/v1/deliveries/replay", json={"status": "succeeded"})).json()[
        "replayed"
    ] == 0
    assert (await session.scalar(select(func.count()).select_from(Delivery))) == 1


async def test_custom_headers_raw_payload_wildcards_and_deliver_at(
    engine: AsyncEngine, session: AsyncSession
) -> None:
    app = create_app(make_settings(endpoints_allow_private_networks=True))
    receiver = FakeReceiver()
    receiver.default = Reply(status=200, body=b"ok")
    await receiver.start()
    sender = Sender(connect_timeout=2, total_timeout=5, snippet_bytes=512)
    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            await register(client, "features@example.com", "Features Org")
            key = await create_api_key(client)

            # Unsafe/reserved headers blocked at creation time.
            for bad_header in ("Webhook-Signature", "Host", "X-Forwarded-For", "Authorization"):
                resp = await client.post(
                    "/v1/endpoints",
                    json={"url": receiver.url(), "custom_headers": {bad_header: "bad"}},
                )
                assert resp.status_code == 422, bad_header

            ep = await create_endpoint(
                client,
                url=receiver.url(),
                event_types=["order.*", "user_created"],
                custom_headers={"X-Tenant-Tier": "gold", "X-Region": "eu-west"},
            )
            await create_endpoint(
                client,
                url="https://hooks.example.com/nonmatch",
                event_types=["billing.*"],
            )

            matched = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "order.item.added", "payload": {"x": 1}},
            )
            assert matched.json()["deliveries"] == 1
            unmatched = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={"type": "userXcreated", "payload": {"x": 2}},
            )
            assert unmatched.json()["deliveries"] == 0

            # Raw payload verbatim delivery & Standard Webhooks signature verification.
            raw_text = '{"z":  1, "a": "preserve-spacing"}'
            raw_ev = await client.post(
                "/v1/events",
                headers={**bearer(key), "Idempotency-Key": "raw-1"},
                json={"type": "order.raw", "raw_payload": raw_text},
            )
            assert raw_ev.status_code == 201
            assert raw_ev.json()["deliveries"] == 1

            replay_raw = await client.post(
                "/v1/events",
                headers={**bearer(key), "Idempotency-Key": "raw-1"},
                json={"type": "order.raw", "raw_payload": raw_text},
            )
            assert replay_raw.status_code == 200
            conflict_raw = await client.post(
                "/v1/events",
                headers={**bearer(key), "Idempotency-Key": "raw-1"},
                json={"type": "order.raw", "raw_payload": '{"z":1}'},
            )
            assert conflict_raw.status_code == 409

            # Delayed deliver_at sets next_attempt_at in future and prevents immediate claim.
            future_at = datetime.now(UTC) + timedelta(minutes=10)
            delayed = await client.post(
                "/v1/events",
                headers=bearer(key),
                json={
                    "type": "order.later",
                    "payload": {"late": True},
                    "deliver_at": future_at.isoformat(),
                },
            )
            assert delayed.status_code == 201
            delayed_deliv = await session.scalar(
                select(Delivery).where(Delivery.event_id == uuid.UUID(delayed.json()["id"]))
            )
            assert delayed_deliv is not None
            assert delayed_deliv.next_attempt_at >= future_at - timedelta(seconds=1)

            too_far = (datetime.now(UTC) + timedelta(days=90)).isoformat()
            assert (
                await client.post(
                    "/v1/events",
                    headers=bearer(key),
                    json={"type": "order.too_late", "payload": {}, "deliver_at": too_far},
                )
            ).status_code == 422

            sessions = async_sessionmaker(engine, expire_on_commit=False)
            processor = DeliveryProcessor(
                sessions=sessions,
                sender=sender,
                resolver=_public_dns,
                address_policy=AddressPolicy(allow_private_networks=True),
                require_https=False,
                secret_box=SecretBox(DEV_ENCRYPTION_KEY),
                backoff=ScheduleBackoff([0]),
                breaker=CircuitBreaker(),
                rate_limiter=_AlwaysAllowLimiter(),
                worker_id="w-feat",
                trusted_url_prefix=receiver.url("/"),
            )
            claimed = await claim_due(sessions, worker_id="w-feat", limit=10, lock_seconds=30)
            assert len(claimed) == 2
            assert delayed_deliv.id not in claimed
            for did in claimed:
                await processor.process(did)

            assert len(receiver.requests) == 2
            raw_req = next(r for r in receiver.requests if r.body.decode("utf-8") == raw_text)
            assert raw_req.headers["x-tenant-tier"] == "gold"
            assert raw_req.headers["x-region"] == "eu-west"
            Verifier(ep["secret"]).verify(raw_req.headers, raw_req.body, now=datetime.now(UTC))
    finally:
        await sender.aclose()
        await receiver.stop()
