"""Reproducible load, DB query-cost, and noisy-neighbor fairness benchmark.

Runs against real PostgreSQL and Redis (defaults to ``relay_test`` so dev data
is untouched). Used to capture after-hardening measurements for
``docs/load-test.md``:

    RELAY_TEST_REDIS_URL=redis://localhost:6380/15 python -m tests.load.benchmark
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import statistics
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from relay.core.live import LivePublisher
from relay.core.redis import create_redis
from relay.core.redis_rate_limit import RedisRateLimiter
from relay.db.models import Base
from relay.db.session import create_engine, create_session_factory
from relay.domain.backoff import ScheduleBackoff
from relay.domain.circuit_breaker import BreakerConfig, CircuitBreaker
from relay.domain.ssrf import AddressPolicy
from relay.main import create_app
from relay.worker.deliver import DeliveryProcessor
from relay.worker.loop import DeliveryWorker
from relay.worker.sender import Sender, system_resolver
from tests.conftest import TEST_DATABASE_URL, make_settings


@dataclass
class KeepAliveStats:
    connections_accepted: int = 0
    requests_received: int = 0


class KeepAliveReceiver:
    """Persistent HTTP/1.1 mock receiver supporting delayed slow tenants."""

    def __init__(self, *, slow_path: str | None = None, slow_delay_s: float = 0.0) -> None:
        self.slow_path = slow_path
        self.slow_delay_s = slow_delay_s
        self.stats = KeepAliveStats()
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.port = 0

    def url(self, path: str = "/hook") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.stats.connections_accepted += 1
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        body_ok = b'{"ok":true}'
        try:
            while True:
                head_bytes = await reader.readuntil(b"\r\n\r\n")
                head = head_bytes.decode("latin-1")
                request_line, *header_lines = head.split("\r\n")
                path = request_line.split(" ")[1]
                headers = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (line.partition(":") for line in header_lines if line)
                }
                content_len = int(headers.get("content-length", "0"))
                if content_len:
                    await reader.readexactly(content_len)
                self.stats.requests_received += 1
                if self.slow_path and path.startswith(self.slow_path) and self.slow_delay_s > 0:
                    await asyncio.sleep(self.slow_delay_s)
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    + f"content-length: {len(body_ok)}\r\n\r\n".encode("ascii")
                    + body_ok
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if task is not None:
                self._tasks.discard(task)
            writer.close()
            with contextlib.suppress(ConnectionError, asyncio.CancelledError):
                await writer.wait_closed()


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((p / 100.0) * (len(ordered) - 1))))
    return round(ordered[idx], 2)


async def _truncate_all(engine: AsyncEngine) -> None:
    tables = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE TABLE {tables} CASCADE"))


async def _flush_redis(redis: Redis) -> None:
    await redis.flushdb()


@dataclass
class SqlCounter:
    total: int = 0

    def attach(self, engine: AsyncEngine) -> Any:
        sync = engine.sync_engine

        def _before(
            conn: Any,
            cursor: Any,
            statement: str,
            parameters: Any,
            context: Any,
            executemany: bool,
        ) -> None:
            self.total += 1

        event.listen(sync, "before_cursor_execute", _before)
        return _before

    def detach(self, engine: AsyncEngine, listener: Any) -> None:
        sync: Engine = engine.sync_engine
        event.remove(sync, "before_cursor_execute", listener)


async def _setup_org_and_key(
    client: AsyncClient, email: str, org_name: str, receiver_urls: list[str]
) -> str:
    reg = await client.post(
        "/v1/auth/register",
        json={"email": email, "password": "benchmark-passphrase", "organization_name": org_name},
    )
    assert reg.status_code == 201, reg.text
    key_res = await client.post("/v1/api-keys", json={"name": "bench"})
    assert key_res.status_code == 201, key_res.text
    api_key = str(key_res.json()["key"])
    for url in receiver_urls:
        ep_res = await client.post("/v1/endpoints", json={"url": url})
        assert ep_res.status_code == 201, ep_res.text
    return api_key


async def bench_ingest(
    *, cache_ttl: int, total_events: int, concurrency: int, batch_size: int = 1, fanout: int = 1
) -> dict[str, Any]:
    settings = make_settings(
        api_key_cache_ttl_seconds=cache_ttl,
        endpoints_allow_private_networks=True,
        ingest_org_rate_limit_per_sec=100_000,
        ingest_key_rate_limit_per_sec=100_000,
        plan_free_monthly_events=1_000_000,
        database_pool_size=25,
    )
    cleanup_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    redis = create_redis(settings)
    try:
        await _truncate_all(cleanup_engine)
        await _flush_redis(redis)
    finally:
        await redis.aclose()
        await cleanup_engine.dispose()

    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client,
    ):
        urls = [f"http://127.0.0.1:65535/unused/{idx}" for idx in range(fanout)]
        api_key = await _setup_org_and_key(
            client,
            f"ingest-{cache_ttl}-{batch_size}-{fanout}@example.com",
            "Ingest Bench",
            urls,
        )
        headers = {"Authorization": f"Bearer {api_key}"}

        # Warm the auth cache cleanly if caching is enabled.
        warm = await client.post(
            "/v1/events", json={"type": "warmup.ping", "payload": {"w": 1}}, headers=headers
        )
        assert warm.status_code == 201

        sql_counter = SqlCounter()
        listener = sql_counter.attach(app.state.engine)
        latencies_ms: list[float] = []
        batches = total_events // batch_size
        queue: asyncio.Queue[int] = asyncio.Queue()
        for i in range(batches):
            queue.put_nowait(i)

        async def _sender() -> None:
            while True:
                try:
                    idx = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                started = time.perf_counter()
                if batch_size == 1:
                    res = await client.post(
                        "/v1/events",
                        json={"type": "order.paid", "payload": {"seq": idx}},
                        headers=headers,
                    )
                    assert res.status_code == 201, res.text
                else:
                    res = await client.post(
                        "/v1/events/batch",
                        json={
                            "items": [
                                {"type": "order.paid", "payload": {"batch": idx, "n": n}}
                                for n in range(batch_size)
                            ]
                        },
                        headers=headers,
                    )
                    assert res.status_code in (200, 207), res.text
                latencies_ms.append((time.perf_counter() - started) * 1000.0)

        t0 = time.perf_counter()
        await asyncio.gather(*[_sender() for _ in range(concurrency)])
        elapsed = time.perf_counter() - t0
        sql_counter.detach(app.state.engine, listener)

    return {
        "events": batches * batch_size,
        "requests": batches,
        "batch_size": batch_size,
        "fanout": fanout,
        "concurrency": concurrency,
        "cache_ttl_s": cache_ttl,
        "elapsed_s": round(elapsed, 3),
        "events_per_sec": round((batches * batch_size) / elapsed, 1),
        "requests_per_sec": round(batches / elapsed, 1),
        "p50_ms": round(statistics.median(latencies_ms), 2),
        "p95_ms": _percentile(latencies_ms, 95),
        "p99_ms": _percentile(latencies_ms, 99),
        "sql_queries_per_request": round(sql_counter.total / batches, 2),
    }


async def bench_delivery_and_sql(
    *, total_deliveries: int = 500, max_keepalive: int = 20
) -> dict[str, Any]:
    settings = make_settings(
        endpoints_allow_private_networks=True,
        ingest_org_rate_limit_per_sec=100_000,
        ingest_key_rate_limit_per_sec=100_000,
        plan_free_monthly_events=1_000_000,
        worker_batch_size=50,
        worker_concurrency=20,
        worker_sweep_interval_seconds=60.0,
        database_pool_size=25,
    )
    receiver = KeepAliveReceiver()
    await receiver.start()
    cleanup_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    redis = create_redis(settings)
    try:
        await _truncate_all(cleanup_engine)
        await _flush_redis(redis)
    finally:
        await redis.aclose()
        await cleanup_engine.dispose()

    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client,
    ):
        urls = [receiver.url(f"/ep/{i}") for i in range(5)]
        api_key = await _setup_org_and_key(
            client, f"delivery-{max_keepalive}@example.com", "Delivery Bench", urls
        )
        events_per_ep = total_deliveries // len(urls)
        for batch_start in range(0, events_per_ep, 50):
            batch_n = min(50, events_per_ep - batch_start)
            res = await client.post(
                "/v1/events/batch",
                json={
                    "items": [
                        {"type": "order.paid", "payload": {"i": batch_start + k}}
                        for k in range(batch_n)
                    ]
                },
                headers={"Authorization": f"Bearer {api_key}"},
            )
            assert res.status_code == 200, res.text

    # Measure pure worker delivery path + exact DB queries per delivery.
    engine = create_engine(settings, application_name="bench-worker")
    sessions = create_session_factory(engine)
    redis_worker = create_redis(settings)
    sender = Sender(
        connect_timeout=5.0,
        total_timeout=15.0,
        snippet_bytes=2048,
        max_keepalive_connections=max_keepalive,
        keepalive_expiry=30.0,
    )
    sql_counter = SqlCounter()
    listener = sql_counter.attach(engine)
    attempt_latencies_ms: list[float] = []

    processor = DeliveryProcessor(
        sessions=sessions,
        sender=sender,
        resolver=system_resolver,
        address_policy=AddressPolicy(allow_private_networks=True),
        require_https=False,
        secret_box=settings.build_secret_box(),
        backoff=ScheduleBackoff([0.0, 5.0, 15.0]),
        breaker=CircuitBreaker(BreakerConfig(5, timedelta(seconds=60), timedelta(seconds=60))),
        rate_limiter=RedisRateLimiter(redis_worker),
        worker_id="bench-worker-1",
        publisher=LivePublisher(redis_worker),
        redis=redis_worker,
    )

    async def _timed_process(delivery_id: Any) -> None:
        started = time.perf_counter()
        await processor.process(delivery_id)
        attempt_latencies_ms.append((time.perf_counter() - started) * 1000.0)

    worker = DeliveryWorker(
        sessions=sessions,
        process=_timed_process,
        poll_interval=0.01,
        batch_size=50,
        concurrency=20,
        lock_seconds=60,
        worker_id="bench-worker-1",
        sweep_interval=60.0,
    )

    t0 = time.perf_counter()
    try:
        while len(attempt_latencies_ms) < total_deliveries:
            claimed = await worker.tick()
            if claimed == 0:
                await asyncio.sleep(0.01)
    finally:
        elapsed = time.perf_counter() - t0
        sql_counter.detach(engine, listener)
        await sender.aclose()
        await redis_worker.aclose()
        await engine.dispose()
        await receiver.stop()

    return {
        "deliveries": len(attempt_latencies_ms),
        "elapsed_s": round(elapsed, 3),
        "deliveries_per_sec": round(len(attempt_latencies_ms) / elapsed, 1),
        "attempt_p50_ms": round(statistics.median(attempt_latencies_ms), 2),
        "attempt_p95_ms": _percentile(attempt_latencies_ms, 95),
        "attempt_p99_ms": _percentile(attempt_latencies_ms, 99),
        "total_sql_queries": sql_counter.total,
        "db_queries_per_delivery": round(sql_counter.total / len(attempt_latencies_ms), 2),
        "tcp_connections_opened": receiver.stats.connections_accepted,
        "requests_per_connection": round(
            receiver.stats.requests_received / max(1, receiver.stats.connections_accepted), 1
        ),
        "keepalive_requests": receiver.stats.requests_received,
    }


async def bench_noisy_tenant_fairness() -> dict[str, Any]:
    settings = make_settings(
        endpoints_allow_private_networks=True,
        ingest_org_rate_limit_per_sec=100_000,
        ingest_key_rate_limit_per_sec=100_000,
        plan_free_monthly_events=1_000_000,
        worker_batch_size=20,
        worker_concurrency=10,
        worker_sweep_interval_seconds=60.0,
        database_pool_size=25,
    )
    receiver = KeepAliveReceiver(slow_path="/noisy", slow_delay_s=0.025)
    await receiver.start()
    cleanup_engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
    redis = create_redis(settings)
    try:
        await _truncate_all(cleanup_engine)
        await _flush_redis(redis)
    finally:
        await redis.aclose()
        await cleanup_engine.dispose()

    noisy_count = 300
    quiet_count = 40
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://bench") as client,
    ):
        # Enqueue ALL 300 noisy events BEFORE the 40 quiet events: strict FIFO would starve quiet.
        noisy_key = await _setup_org_and_key(
            client, "noisy@example.com", "Noisy Tenant", [receiver.url("/noisy")]
        )
        for batch_start in range(0, noisy_count, 50):
            res = await client.post(
                "/v1/events/batch",
                json={
                    "items": [
                        {"type": "bulk.event", "payload": {"n": batch_start + k}}
                        for k in range(min(50, noisy_count - batch_start))
                    ]
                },
                headers={"Authorization": f"Bearer {noisy_key}"},
            )
            assert res.status_code == 200, res.text

        quiet_key = await _setup_org_and_key(
            client, "quiet@example.com", "Quiet Tenant", [receiver.url("/quiet")]
        )
        res = await client.post(
            "/v1/events/batch",
            json={
                "items": [{"type": "quiet.event", "payload": {"n": k}} for k in range(quiet_count)]
            },
            headers={"Authorization": f"Bearer {quiet_key}"},
        )
        assert res.status_code == 200, res.text

    engine = create_engine(settings, application_name="bench-fairness")
    sessions = create_session_factory(engine)
    redis_worker = create_redis(settings)
    sender = Sender(
        connect_timeout=5.0,
        total_timeout=15.0,
        snippet_bytes=2048,
        max_keepalive_connections=20,
        keepalive_expiry=30.0,
    )
    processor = DeliveryProcessor(
        sessions=sessions,
        sender=sender,
        resolver=system_resolver,
        address_policy=AddressPolicy(allow_private_networks=True),
        require_https=False,
        secret_box=settings.build_secret_box(),
        backoff=ScheduleBackoff([0.0, 5.0]),
        breaker=CircuitBreaker(BreakerConfig(5, timedelta(seconds=60), timedelta(seconds=60))),
        rate_limiter=RedisRateLimiter(redis_worker),
        worker_id="bench-fairness",
        publisher=LivePublisher(redis_worker),
        redis=redis_worker,
    )
    worker = DeliveryWorker(
        sessions=sessions,
        process=processor.process,
        poll_interval=0.005,
        batch_size=20,
        concurrency=10,
        lock_seconds=60,
        worker_id="bench-fairness",
        sweep_interval=60.0,
    )

    try:
        t0 = time.perf_counter()
        # Drain in real concurrent worker run.
        stop_check = asyncio.Event()

        async def _watch() -> dict[str, Any]:
            quiet_done_at: float | None = None
            all_done_at: float | None = None
            first_40_quiet = 0
            checked_first_wave = False
            while True:
                async with engine.connect() as conn:
                    rows = (
                        await conn.execute(
                            text(
                                """
                                SELECT o.name, d.status, count(*) AS n
                                FROM deliveries d
                                JOIN organizations o ON o.id = d.org_id
                                GROUP BY o.name, d.status
                                """
                            )
                        )
                    ).all()
                counts = {(r.name, r.status): int(r.n) for r in rows}
                q_succ = counts.get(("Quiet Tenant", "succeeded"), 0)
                n_succ = counts.get(("Noisy Tenant", "succeeded"), 0)
                total_succ = q_succ + n_succ
                if not checked_first_wave and total_succ >= 40:
                    first_40_quiet = q_succ
                    checked_first_wave = True
                if quiet_done_at is None and q_succ == quiet_count:
                    quiet_done_at = time.perf_counter() - t0
                if total_succ == noisy_count + quiet_count:
                    all_done_at = time.perf_counter() - t0
                    worker.request_stop()
                    stop_check.set()
                    return {
                        "noisy_queued": noisy_count,
                        "quiet_queued": quiet_count,
                        "quiet_share_in_first_40_deliveries": f"{first_40_quiet}/40",
                        "quiet_drained_at_s": round(quiet_done_at or 0.0, 3),
                        "noisy_finished_at_s": round(all_done_at, 3),
                        "fifo_baseline_quiet_in_first_40": "0/40",
                    }
                await asyncio.sleep(0.02)

        results, _ = await asyncio.gather(_watch(), worker.run())
        typed_results: dict[str, Any] = results
    finally:
        await sender.aclose()
        await redis_worker.aclose()
        await engine.dispose()
        await receiver.stop()

    return typed_results


async def run_all() -> dict[str, Any]:
    ingest_uncached = await bench_ingest(
        cache_ttl=0, total_events=400, concurrency=20, batch_size=1
    )
    ingest_cached = await bench_ingest(cache_ttl=60, total_events=400, concurrency=20, batch_size=1)
    ingest_batch = await bench_ingest(
        cache_ttl=60, total_events=2500, concurrency=10, batch_size=50
    )
    ingest_batch_matrix = [
        await bench_ingest(
            cache_ttl=60, total_events=b * 30, concurrency=10, batch_size=b, fanout=f
        )
        for b, f in ((10, 1), (50, 1), (100, 1), (50, 5), (50, 10))
    ]
    delivery_pooled = await bench_delivery_and_sql(total_deliveries=1000, max_keepalive=20)
    delivery_no_keepalive = await bench_delivery_and_sql(total_deliveries=1000, max_keepalive=0)
    fairness = await bench_noisy_tenant_fairness()
    return {
        "ingest_single_uncached": ingest_uncached,
        "ingest_single_cached": ingest_cached,
        "ingest_batch_50": ingest_batch,
        "ingest_batch_matrix": ingest_batch_matrix,
        "delivery_no_keepalive": delivery_no_keepalive,
        "delivery_pooled": delivery_pooled,
        "noisy_tenant_fairness": fairness,
    }


def main() -> None:
    results = asyncio.run(run_all())
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
