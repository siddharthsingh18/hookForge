"""Phase 1 tests: fair claiming, probe caps, refilling worker pool, lock-free success, sweeps."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from relay.core.config import Settings
from relay.db.models import Delivery, Endpoint
from relay.worker.claim import claim_due, sweep_expired_if_due
from relay.worker.loop import DeliveryWorker
from tests.conftest import TEST_REDIS_URL, make_settings
from tests.integration.fake_receiver import FakeReceiver, Reply
from tests.integration.helpers import create_api_key, register
from tests.integration.test_worker import Org, Pipeline

pytestmark = pytest.mark.integration


@pytest.fixture
def settings() -> Settings:
    return make_settings(endpoints_allow_private_networks=True)


@pytest.fixture
async def receiver() -> AsyncIterator[FakeReceiver]:
    receiver = FakeReceiver()
    await receiver.start()
    try:
        yield receiver
    finally:
        await receiver.stop()


@pytest.fixture
async def pipeline(engine: AsyncEngine) -> AsyncIterator[Pipeline]:
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    pipeline = Pipeline(engine, redis)
    try:
        yield pipeline
    finally:
        await pipeline.aclose()
        await redis.aclose()


@pytest.fixture
async def org(client: AsyncClient) -> Org:
    await register(client)
    return Org(client, await create_api_key(client))


# ------------------------------------------------ open breaker & throttle skip
async def test_claim_skips_open_breaker_and_limits_recovery_probes(
    client: AsyncClient, other_client: AsyncClient, pipeline: Pipeline, session: AsyncSession
) -> None:
    await register(client, "a@example.com", "Org A")
    org_a = Org(client, await create_api_key(client))
    healthy = await org_a.endpoint("https://healthy.example.test/h")
    cooling = await org_a.endpoint("https://cooling.example.test/h")
    recovering_1 = await org_a.endpoint("https://r1.example.test/h")
    recovering_2 = await org_a.endpoint("https://r2.example.test/h")
    recovering_3 = await org_a.endpoint("https://r3.example.test/h")

    for _ in range(3):
        await org_a.emit("order.paid")

    await session.execute(
        text(
            "UPDATE endpoints SET breaker_state = 'open', breaker_opened_at = now() WHERE id = :id"
        ),
        {"id": cooling["id"]},
    )
    for ep in (recovering_1, recovering_2, recovering_3):
        await session.execute(
            text(
                "UPDATE endpoints SET breaker_state = 'open', "
                "breaker_opened_at = now() - interval '120 seconds' WHERE id = :id"
            ),
            {"id": ep["id"]},
        )
    await session.commit()

    claimed = await claim_due(
        pipeline.sessions,
        worker_id="w1",
        limit=20,
        lock_seconds=60,
        breaker_cooldown_seconds=60,
        max_probes=2,
    )
    rows = (await session.scalars(select(Delivery).where(Delivery.id.in_(claimed)))).all()
    by_ep = [str(r.endpoint_id) for r in rows]

    # Cooling endpoint is never claimed; healthy gets all 3; at most 2 probes total (1 each).
    assert cooling["id"] not in by_ep
    assert by_ep.count(healthy["id"]) == 3
    probe_count = sum(by_ep.count(ep["id"]) for ep in (recovering_1, recovering_2, recovering_3))
    assert probe_count == 2
    for ep in (recovering_1, recovering_2, recovering_3):
        assert by_ep.count(ep["id"]) <= 1


async def test_claim_skips_throttled_endpoints_until_window_expires(
    org: Org, receiver: FakeReceiver, pipeline: Pipeline, session: AsyncSession
) -> None:
    ep = await org.endpoint(receiver.url(), rate_limit_per_sec=1)
    for n in range(4):
        await org.emit(n=n)

    # Tick 1 claims at most 1 (rate_limit_per_sec=1) and sends it.
    assert await pipeline.tick() == 1
    # Tick 2 hits the empty Redis bucket, sets Endpoint.throttled_until, and postpones 1 row.
    assert await pipeline.tick() == 1
    endpoint = await session.get_one(Endpoint, uuid.UUID(ep["id"]))
    assert endpoint.throttled_until is not None

    # Immediately afterwards, claim_due skips the throttled endpoint completely.
    assert await claim_due(pipeline.sessions, worker_id="w1", limit=10, lock_seconds=60) == []


# --------------------------------------------------------- cross-tenant fairness
async def test_fair_claiming_prevents_one_bursty_org_from_starving_another(
    client: AsyncClient, other_client: AsyncClient, pipeline: Pipeline, session: AsyncSession
) -> None:
    await register(client, "burst@example.com", "Burst Org")
    burst_org = Org(client, await create_api_key(client))
    ep_a = await burst_org.endpoint("https://burst.example.test/h")

    await register(other_client, "quiet@example.com", "Quiet Org")
    quiet_org = Org(other_client, await create_api_key(other_client))
    ep_b = await quiet_org.endpoint("https://quiet.example.test/h")

    for i in range(20):
        await burst_org.emit(n=i)
    await session.execute(
        text("UPDATE deliveries SET next_attempt_at = now() - interval '60 seconds'")
    )
    await session.commit()

    for i in range(4):
        await quiet_org.emit(n=i)

    claimed = await claim_due(pipeline.sessions, worker_id="w1", limit=8, lock_seconds=60)
    rows = (await session.scalars(select(Delivery).where(Delivery.id.in_(claimed)))).all()
    ep_ids = [str(r.endpoint_id) for r in rows]

    assert ep_ids.count(ep_b["id"]) == 4
    assert ep_ids.count(ep_a["id"]) == 4


# ------------------------------------------ bounded refilling pool & lease keepalive
async def test_refilling_pool_does_not_stall_behind_slow_delivery_and_renews_leases(
    org: Org, pipeline: Pipeline, session: AsyncSession
) -> None:
    await org.endpoint("https://slow-and-fast.example.test/h")
    slow_id = uuid.UUID(await org.emit("order.paid", kind="slow"))
    for i in range(6):
        await org.emit("order.paid", kind=f"fast-{i}")

    slow_delivery_id = await session.scalar(select(Delivery.id).where(Delivery.event_id == slow_id))
    assert slow_delivery_id is not None

    max_active = 0
    current_active = 0
    fast_done = asyncio.Event()
    fast_completed = 0
    renewed_observed = False

    async def process(delivery_id: uuid.UUID) -> None:
        nonlocal max_active, current_active, fast_completed, renewed_observed
        current_active += 1
        max_active = max(max_active, current_active)
        try:
            if delivery_id == slow_delivery_id:
                async with pipeline.sessions() as check_session:
                    initial = await check_session.scalar(
                        select(Delivery.locked_until).where(Delivery.id == delivery_id)
                    )
                await asyncio.sleep(0.35)
                async with pipeline.sessions() as check_session:
                    after = await check_session.scalar(
                        select(Delivery.locked_until).where(Delivery.id == delivery_id)
                    )
                renewed_observed = initial is not None and after is not None and after > initial
            else:
                await asyncio.sleep(0.01)
                fast_completed += 1
                if fast_completed == 6:
                    fast_done.set()
            async with pipeline.sessions() as done_session:
                await done_session.execute(
                    text("UPDATE deliveries SET status = 'succeeded' WHERE id = :id"),
                    {"id": delivery_id},
                )
                await done_session.commit()
        finally:
            current_active -= 1

    worker = DeliveryWorker(
        sessions=pipeline.sessions,
        process=process,
        poll_interval=0.02,
        batch_size=10,
        concurrency=2,
        lock_seconds=0.3,
        worker_id="pool-worker",
        sweep_interval=0,
    )
    run_task = asyncio.create_task(worker.run())
    try:
        # All 6 fast deliveries finish while the 0.35s slow delivery holds slot 1.
        await asyncio.wait_for(fast_done.wait(), timeout=2.0)
        assert max_active <= 2
    finally:
        worker.request_stop()
        await asyncio.wait_for(run_task, timeout=2.0)

    assert renewed_observed is True
    assert {d.status for d in await session.scalars(select(Delivery))} == {"succeeded"}


# ------------------------------- lock-free healthy success & total_attempts
async def test_healthy_success_does_not_lock_endpoint_and_avoids_attempt_count_query(
    org: Org,
    receiver: FakeReceiver,
    pipeline: Pipeline,
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    ep = await org.endpoint(receiver.url())
    await org.emit()

    # Hold FOR UPDATE on the endpoint row in another session; healthy delivery still finishes.
    async with AsyncSession(engine) as locker:
        await locker.scalar(
            select(Endpoint).where(Endpoint.id == uuid.UUID(ep["id"])).with_for_update()
        )
        queries: list[str] = []

        def capture(_conn: object, _cursor: object, stmt: str, *_args: object) -> None:
            queries.append(stmt)

        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            started = time.monotonic()
            assert await pipeline.tick() == 1
            elapsed = time.monotonic() - started
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)
        await locker.rollback()

    assert elapsed < 1.0
    assert not any("SELECT count(*)" in q and "attempts" in q for q in queries)
    delivery = await session.scalar(select(Delivery))
    assert delivery is not None
    assert delivery.status == "succeeded"
    assert delivery.total_attempts == 1


async def test_total_attempts_monotonic_and_concurrent_failures_preserve_breaker(
    org: Org, receiver: FakeReceiver, pipeline: Pipeline, session: AsyncSession
) -> None:
    receiver.default = Reply(status=500)
    await org.endpoint(receiver.url())
    await org.emit()
    processor = pipeline.processor(failure_threshold=10, schedule=[0])

    await pipeline.tick(processor)
    delivery = await session.scalar(select(Delivery))
    assert delivery is not None
    assert delivery.status == "dead"
    assert delivery.total_attempts == 1

    await org.client.post(f"/v1/deliveries/{delivery.id}/replay")
    receiver.default = Reply(status=200)
    await pipeline.tick(processor)
    await session.refresh(delivery)
    assert delivery.attempts == 1
    assert delivery.total_attempts == 2

    # Concurrent failures on the same endpoint must not drop consecutive_failures.
    receiver.default = Reply(status=500)
    for n in range(4):
        await org.emit(n=n)
    claimed = await claim_due(pipeline.sessions, worker_id="w1", limit=10, lock_seconds=60)
    p1 = pipeline.processor(worker_id="w1", failure_threshold=10)
    await asyncio.gather(*(p1.process(d_id) for d_id in claimed))
    endpoint = await session.scalar(select(Endpoint))
    assert endpoint is not None
    assert endpoint.consecutive_failures == 4


# --------------------------------------------------- coordinated lease sweep
async def test_sweep_expired_if_due_runs_once_per_interval_across_workers(
    org: Org, pipeline: Pipeline, session: AsyncSession
) -> None:
    await org.endpoint("https://example.test/h")
    for n in range(2):
        await org.emit(n=n)
    await claim_due(pipeline.sessions, worker_id="dead", limit=10, lock_seconds=60)
    await session.execute(text("UPDATE deliveries SET locked_until = now() - interval '5 seconds'"))
    await session.commit()

    results = await asyncio.gather(
        *(
            sweep_expired_if_due(pipeline.sessions, min_interval=timedelta(seconds=30))
            for _ in range(4)
        )
    )
    recovered_counts = sorted(len(r) for r in results)
    assert recovered_counts == [0, 0, 0, 2]

    # Expire again immediately: second sweep within 30s is skipped.
    await claim_due(pipeline.sessions, worker_id="dead-2", limit=10, lock_seconds=60)
    await session.execute(text("UPDATE deliveries SET locked_until = now() - interval '5 seconds'"))
    await session.commit()
    assert await sweep_expired_if_due(pipeline.sessions, min_interval=timedelta(seconds=30)) == []


async def test_stale_worker_after_lease_expiry_assigns_monotonic_attempt_number(
    org: Org, receiver: FakeReceiver, pipeline: Pipeline, session: AsyncSession
) -> None:
    """Two workers overlapping across a lease expiry must produce [1, 2], never [1, 1]."""
    receiver.reply_with(Reply(status=200, body=b"ok"), Reply(status=500, body=b"stale-fail"))
    await org.endpoint(receiver.url().replace("127.0.0.1", "hook.example.test"))
    await org.emit()

    entered_send = asyncio.Event()
    resume_send = asyncio.Event()

    async def gated_resolver(host: str, port: int) -> list[str]:
        entered_send.set()
        await resume_send.wait()
        return ["127.0.0.1"]

    async def fast_resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1"]

    (delivery_id,) = await claim_due(
        pipeline.sessions, worker_id="stale-worker", limit=10, lock_seconds=60
    )
    stale_task = asyncio.create_task(
        pipeline.processor(
            worker_id="stale-worker", resolver=gated_resolver, failure_threshold=1
        ).process(delivery_id)
    )
    await asyncio.wait_for(entered_send.wait(), timeout=2.0)

    # Expire stale-worker's lease and let worker-2 recover, send, and succeed.
    await session.execute(text("UPDATE deliveries SET locked_until = now() - interval '1 second'"))
    await session.commit()
    assert (
        await pipeline.tick(
            pipeline.processor(worker_id="worker-2", resolver=fast_resolver, failure_threshold=1),
            worker_id="worker-2",
        )
        == 1
    )

    # Now stale-worker finishes sending and records its attempt.
    resume_send.set()
    await asyncio.wait_for(stale_task, timeout=2.0)

    session.expire_all()
    delivery = await session.get_one(Delivery, delivery_id)
    endpoint = await session.get_one(Endpoint, delivery.endpoint_id)
    from relay.db.models import Attempt

    rows = list(
        await session.scalars(
            select(Attempt)
            .where(Attempt.delivery_id == delivery_id)
            .order_by(Attempt.attempt_number, Attempt.started_at)
        )
    )
    assert [row.attempt_number for row in rows] == [1, 2]
    assert delivery.total_attempts == 2
    assert delivery.status == "succeeded"
    assert delivery.attempts == 1
    assert delivery.locked_by is None
    assert delivery.locked_until is None
    assert endpoint.breaker_state == "closed"
    assert endpoint.consecutive_failures == 0


async def test_stale_worker_finishing_before_new_owner_does_not_steal_lease(
    org: Org, receiver: FakeReceiver, pipeline: Pipeline, session: AsyncSession
) -> None:
    """If stale-worker records while worker-2 still holds the lease, attempts are [1, 2]
    and the active lease stays intact."""
    receiver.reply_with(Reply(status=500, body=b"stale-fail"), Reply(status=200, body=b"ok"))
    await org.endpoint(receiver.url().replace("127.0.0.1", "hook.example.test"))
    await org.emit()

    w1_ready = asyncio.Event()
    w1_resume = asyncio.Event()
    w2_ready = asyncio.Event()
    w2_resume = asyncio.Event()

    async def w1_resolver(host: str, port: int) -> list[str]:
        w1_ready.set()
        await w1_resume.wait()
        return ["127.0.0.1"]

    async def w2_resolver(host: str, port: int) -> list[str]:
        w2_ready.set()
        await w2_resume.wait()
        return ["127.0.0.1"]

    (delivery_id,) = await claim_due(
        pipeline.sessions, worker_id="stale-worker", limit=10, lock_seconds=60
    )
    t1 = asyncio.create_task(
        pipeline.processor(
            worker_id="stale-worker", resolver=w1_resolver, failure_threshold=1
        ).process(delivery_id)
    )
    await asyncio.wait_for(w1_ready.wait(), timeout=2.0)

    await session.execute(text("UPDATE deliveries SET locked_until = now() - interval '1 second'"))
    await session.commit()
    await sweep_expired_if_due(pipeline.sessions, min_interval=timedelta(seconds=0))
    (claimed_2,) = await claim_due(
        pipeline.sessions, worker_id="worker-2", limit=10, lock_seconds=60
    )
    assert claimed_2 == delivery_id

    t2 = asyncio.create_task(
        pipeline.processor(worker_id="worker-2", resolver=w2_resolver, failure_threshold=1).process(
            delivery_id
        )
    )
    await asyncio.wait_for(w2_ready.wait(), timeout=2.0)

    # Stale worker records first while worker-2 is still in_flight.
    w1_resume.set()
    await asyncio.wait_for(t1, timeout=2.0)

    session.expire_all()
    mid = await session.get_one(Delivery, delivery_id)
    assert mid.status == "in_flight"
    assert mid.locked_by == "worker-2"
    assert mid.total_attempts == 1
    assert mid.attempts == 0

    # Worker-2 now finishes and succeeds; attempt numbers are [1, 2].
    w2_resume.set()
    await asyncio.wait_for(t2, timeout=2.0)

    session.expire_all()
    final = await session.get_one(Delivery, delivery_id)
    from relay.db.models import Attempt

    rows = list(
        await session.scalars(
            select(Attempt)
            .where(Attempt.delivery_id == delivery_id)
            .order_by(Attempt.attempt_number)
        )
    )
    assert [r.attempt_number for r in rows] == [1, 2]
    assert final.total_attempts == 2
    assert final.attempts == 1
    assert final.status == "succeeded"
    assert final.locked_by is None
