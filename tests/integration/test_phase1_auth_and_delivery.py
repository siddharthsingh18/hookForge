"""Phase 1 tests: RETURNING create_event, Redis API key cache, and HTTP pooling/failover."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from relay.core.config import Settings
from relay.db.models import ApiKey, Delivery
from relay.domain.enums import ErrorKind
from relay.services import api_keys as api_key_service
from relay.services import events as event_service
from relay.worker.sender import Sender
from tests.conftest import TEST_REDIS_URL, make_settings
from tests.integration.fake_receiver import FakeReceiver
from tests.integration.helpers import create_api_key, create_endpoint, register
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
async def redis() -> AsyncIterator[Redis]:
    client = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def pipeline(engine: AsyncEngine) -> AsyncIterator[Pipeline]:
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    pipeline = Pipeline(engine, redis)
    try:
        yield pipeline
    finally:
        await pipeline.aclose()
        await redis.aclose()


# ------------------------------------------------------ INSERT ... RETURNING
async def test_create_event_uses_returning_without_post_commit_select(
    client: AsyncClient, engine: AsyncEngine, session: AsyncSession
) -> None:
    body = await register(client)
    org_id = uuid.UUID(body["organizations"][0]["id"])
    await create_endpoint(client)

    queries: list[str] = []

    def capture(_conn: object, _cursor: object, stmt: str, *_args: object) -> None:
        queries.append(stmt)

    async with AsyncSession(engine, expire_on_commit=False) as own_session:
        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            result = await event_service.create_event(
                own_session,
                org_id=org_id,
                event_type="order.paid",
                payload={"ok": True},
                idempotency_key=None,
            )
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)

    assert result.event.created_at is not None
    assert result.deliveries_created == 1
    assert any("RETURNING events.id, events.created_at" in q for q in queries)
    assert not any(q.lstrip().upper().startswith("SELECT") and "FROM events" in q for q in queries)


# ------------------------------------------------------- Redis API key caching
async def test_api_key_cache_avoids_db_queries_invalidates_on_revoke_and_batches_last_used(
    client: AsyncClient, engine: AsyncEngine, redis: Redis, session: AsyncSession
) -> None:
    body = await register(client)
    org_id = body["organizations"][0]["id"]
    user_id = uuid.UUID(body["user"]["id"])
    created = (await client.post("/v1/api-keys", json={"name": "cached"})).json()
    key = created["key"]
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    t0 = datetime.now(UTC)
    # 1. Cache miss: hits DB, sets initial last_used_at, populates Redis.
    async with sessions() as auth_session:
        first = await api_key_service.authenticate_api_key(
            auth_session, key, now=t0, redis=redis, cache_ttl_seconds=60
        )
    assert first is not None
    assert str(first.org_id) == org_id

    # 2. Cache hit: zero SQL queries executed.
    queries: list[str] = []

    def capture(_conn: object, _cursor: object, stmt: str, *_args: object) -> None:
        queries.append(stmt)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with sessions() as auth_session:
            second = await api_key_service.authenticate_api_key(
                auth_session, key, now=t0 + timedelta(seconds=5), redis=redis, cache_ttl_seconds=60
            )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert second == first
    assert queries == []

    # 3. After debounce window (>60s), batched last_used_at updates on flush.
    await redis.delete(f"apikey:seen:{first.id}")
    t1 = t0 + timedelta(minutes=2)
    async with sessions() as auth_session:
        await api_key_service.authenticate_api_key(
            auth_session, key, now=t1, redis=redis, cache_ttl_seconds=60
        )
    assert await api_key_service.flush_last_used_at(sessions, redis) == 1
    stored_last_used = await session.scalar(
        select(ApiKey.last_used_at).where(ApiKey.id == first.id)
    )
    assert stored_last_used is not None
    assert abs((stored_last_used - t1).total_seconds()) < 1

    # 4. Revocation immediately invalidates the Redis cache.
    async with sessions() as rev_session:
        await api_key_service.revoke_api_key(
            rev_session,
            org_id=first.org_id,
            key_id=first.id,
            actor_user_id=user_id,
            now=t1,
            redis=redis,
            cache_ttl_seconds=60,
        )
    async with sessions() as auth_session:
        revoked = await api_key_service.authenticate_api_key(
            auth_session, key, now=t1, redis=redis, cache_ttl_seconds=60
        )
    assert revoked is None


async def test_api_key_auth_falls_back_to_postgres_when_redis_is_unavailable(
    client: AsyncClient, engine: AsyncEngine
) -> None:
    await register(client)
    key = await create_api_key(client, "fallback")
    down_redis = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as auth_session:
            result = await api_key_service.authenticate_api_key(
                auth_session, key, now=datetime.now(UTC), redis=down_redis, cache_ttl_seconds=60
            )
        assert result is not None
    finally:
        await down_redis.aclose()


# ---------------------------------------------- multi-IP failover & keep-alive
async def test_delivery_fails_over_to_second_vetted_ip_when_first_refuses_connection(
    client: AsyncClient, receiver: FakeReceiver, pipeline: Pipeline, session: AsyncSession
) -> None:
    await register(client)
    org = Org(client, await create_api_key(client))
    await org.endpoint(receiver.url(host="dualstack.example.test"))
    await org.emit()

    async def dualstack_resolver(host: str, port: int) -> Sequence[str]:
        # FakeReceiver listens only on 127.0.0.1; ::1 refuses connection.
        return ["::1", "127.0.0.1"]

    await pipeline.tick(pipeline.processor(resolver=dualstack_resolver))

    assert len(receiver.requests) == 1
    delivery = await session.scalar(select(Delivery))
    assert delivery is not None
    assert delivery.status == "succeeded"


async def test_sender_reuses_keepalive_connections_and_isolates_pools_by_hostname() -> None:
    connections_opened = 0
    requests_handled = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections_opened, requests_handled
        connections_opened += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                requests_handled += 1
                lines = head.decode("latin-1").split("\r\n")[1:]
                headers = {
                    k.strip().lower(): v.strip()
                    for k, _, v in (line.partition(":") for line in lines if line)
                }
                length = int(headers.get("content-length", "0"))
                if length:
                    await reader.readexactly(length)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    sender = Sender(connect_timeout=2, total_timeout=5, snippet_bytes=64)
    try:
        from relay.domain.ssrf import ResolvedTarget

        alpha = ResolvedTarget("http", "alpha.example.test", port, "127.0.0.1")
        beta = ResolvedTarget("http", "beta.example.test", port, "127.0.0.1")
        for _ in range(3):
            res = await sender.send(f"http://alpha.example.test:{port}/h", alpha, {}, b"{}")
            assert res.error_kind is None

        assert requests_handled == 3
        assert connections_opened == 1

        # Distinct hostname resolving to the same IP gets its own pool entry.
        res_beta = await sender.send(f"http://beta.example.test:{port}/h", beta, {}, b"{}")
        assert res_beta.error_kind is None
        assert len(sender._transport._pools) == 2
        assert ("http", "alpha.example.test", port, "127.0.0.1") in sender._transport._pools
        assert ("http", "beta.example.test", port, "127.0.0.1") in sender._transport._pools
        assert connections_opened == 2

        # Sanity: empty target list returns DNS error cleanly.
        empty = await sender.send_many(f"http://alpha.example.test:{port}/h", (), {}, b"{}")
        assert empty.error_kind is ErrorKind.DNS
    finally:
        await sender.aclose()
        server.close()
        await server.wait_closed()
