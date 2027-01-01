"""API keys: how a customer's backend authenticates when it sends events."""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core import security
from relay.core.errors import AppError
from relay.core.logging import get_logger
from relay.db.models import ApiKey
from relay.services import audit

log = get_logger("relay.api_keys")

# last_used_at is informational; updating it at most once a minute avoids a
# database write on every single event.
_LAST_USED_RESOLUTION = timedelta(minutes=1)
_LAST_USED_HASH = "apikey:last_used"

_CACHE_IF_NOT_REVOKED = """
if redis.call('EXISTS', KEYS[2]) == 0 then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
    return 1
end
return 0
"""

_POP_ALL_HASH = """
local entries = redis.call('HGETALL', KEYS[1])
if #entries > 0 then
    redis.call('DEL', KEYS[1])
end
return entries
"""

_BATCH_UPDATE_LAST_USED = text(
    """
    UPDATE api_keys AS k
    SET last_used_at = GREATEST(COALESCE(k.last_used_at, v.ts), v.ts)
    FROM (
        SELECT unnest(CAST(:ids AS uuid[])) AS id,
               unnest(CAST(:timestamps AS timestamptz[])) AS ts
    ) AS v
    WHERE k.id = v.id
    """
)


@dataclass(frozen=True, slots=True)
class AuthenticatedApiKey:
    id: uuid.UUID
    org_id: uuid.UUID


def _auth_cache_key(key_hash: str) -> str:
    return f"apikey:auth:{key_hash}"


def _revoked_cache_key(key_hash: str) -> str:
    return f"apikey:revoked:{key_hash}"


def _seen_debounce_key(key_id: uuid.UUID) -> str:
    return f"apikey:seen:{key_id}"


async def create_api_key(
    session: AsyncSession, *, org_id: uuid.UUID, name: str, actor_user_id: uuid.UUID, live: bool
) -> tuple[ApiKey, str]:
    """Create a key. The second value is the full key: it is returned exactly
    once, here, and cannot be recovered afterwards."""
    key, prefix, key_hash = security.new_api_key(live=live)
    api_key = ApiKey(org_id=org_id, name=name.strip(), prefix=prefix, key_hash=key_hash)
    session.add(api_key)
    await session.flush()
    audit.record(
        session,
        org_id=org_id,
        actor_user_id=actor_user_id,
        action="api_key.created",
        target_type="api_key",
        target_id=api_key.id,
        details={"name": api_key.name, "prefix": prefix},
    )
    await session.commit()
    return api_key, key


async def list_api_keys(session: AsyncSession, org_id: uuid.UUID) -> list[ApiKey]:
    result = await session.scalars(
        select(ApiKey).where(ApiKey.org_id == org_id).order_by(ApiKey.created_at.desc(), ApiKey.id)
    )
    return list(result)


async def revoke_api_key(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    key_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    now: datetime,
    redis: Redis | None = None,
    cache_ttl_seconds: int = 60,
) -> None:
    # The org_id filter is the tenancy boundary: another organisation's key id
    # behaves exactly like one that doesn't exist.
    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.org_id == org_id)
    )
    if api_key is None:
        raise AppError(404, "api_key_not_found", "No such API key.")
    if api_key.revoked_at is None:
        api_key.revoked_at = now
        audit.record(
            session,
            org_id=org_id,
            actor_user_id=actor_user_id,
            action="api_key.revoked",
            target_type="api_key",
            target_id=api_key.id,
        )
    await session.commit()

    if redis is not None:
        tombstone_ttl = max(cache_ttl_seconds, 60)
        try:
            async with redis.pipeline(transaction=True) as pipe:
                pipe.delete(_auth_cache_key(api_key.key_hash))
                pipe.set(_revoked_cache_key(api_key.key_hash), "1", ex=tombstone_ttl)
                pipe.hdel(_LAST_USED_HASH, str(api_key.id))
                await pipe.execute()
        except RedisError as exc:
            log.warning("api_keys.redis_unavailable", op="revoke", error=type(exc).__name__)


async def _queue_last_used(redis: Redis, key_id: uuid.UUID, now: datetime) -> None:
    resolution = int(_LAST_USED_RESOLUTION.total_seconds())
    if await redis.set(_seen_debounce_key(key_id), "1", ex=resolution, nx=True):
        await redis.hset(_LAST_USED_HASH, str(key_id), now.isoformat())


async def authenticate_api_key(
    session: AsyncSession,
    key: str,
    *,
    now: datetime,
    redis: Redis | None = None,
    cache_ttl_seconds: int = 60,
) -> AuthenticatedApiKey | None:
    """Return the active key matching ``key``, or ``None``.

    Uses Redis with a short TTL when available and falls back cleanly to
    PostgreSQL if Redis is down.
    """
    if not key.startswith(security.API_KEY_MARKER):
        return None
    key_hash = security.hash_token(key)
    redis_up = redis is not None and cache_ttl_seconds > 0

    if redis_up and redis is not None:
        try:
            async with redis.pipeline(transaction=False) as pipe:
                pipe.exists(_revoked_cache_key(key_hash))
                pipe.get(_auth_cache_key(key_hash))
                is_revoked, cached = await pipe.execute()
            if is_revoked:
                return None
            if cached is not None:
                data = json.loads(cached)
                authenticated = AuthenticatedApiKey(
                    id=uuid.UUID(data["id"]), org_id=uuid.UUID(data["org_id"])
                )
                try:
                    await _queue_last_used(redis, authenticated.id, now)
                except RedisError as exc:
                    log.warning(
                        "api_keys.redis_unavailable", op="last_used", error=type(exc).__name__
                    )
                return authenticated
        except (RedisError, ValueError, KeyError, TypeError) as exc:
            log.warning("api_keys.redis_unavailable", op="lookup", error=type(exc).__name__)
            redis_up = False

    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None))
    )
    if api_key is None:
        return None

    authenticated = AuthenticatedApiKey(id=api_key.id, org_id=api_key.org_id)

    if redis_up and redis is not None:
        try:
            if api_key.last_used_at is None:
                await session.execute(
                    update(ApiKey).where(ApiKey.id == api_key.id).values(last_used_at=now)
                )
                await session.commit()
                await redis.set(
                    _seen_debounce_key(api_key.id),
                    "1",
                    ex=int(_LAST_USED_RESOLUTION.total_seconds()),
                )
            elif now - api_key.last_used_at > _LAST_USED_RESOLUTION:
                await _queue_last_used(redis, api_key.id, now)
            payload = json.dumps({"id": str(api_key.id), "org_id": str(api_key.org_id)})
            script = redis.register_script(_CACHE_IF_NOT_REVOKED)
            await script(
                keys=[_auth_cache_key(key_hash), _revoked_cache_key(key_hash)],
                args=[payload, cache_ttl_seconds],
            )
            return authenticated
        except RedisError as exc:
            log.warning("api_keys.redis_unavailable", op="populate", error=type(exc).__name__)

    if api_key.last_used_at is None or now - api_key.last_used_at > _LAST_USED_RESOLUTION:
        await session.execute(
            update(ApiKey).where(ApiKey.id == api_key.id).values(last_used_at=now)
        )
        await session.commit()
    return authenticated


async def flush_last_used_at(sessions: async_sessionmaker[AsyncSession], redis: Redis) -> int:
    """Persist buffered ``last_used_at`` timestamps in one batched UPDATE."""
    try:
        script = redis.register_script(_POP_ALL_HASH)
        raw = cast(list[str], await script(keys=[_LAST_USED_HASH]))
    except RedisError as exc:
        log.warning("api_keys.redis_unavailable", op="flush", error=type(exc).__name__)
        return 0

    if not raw:
        return 0

    pairs = dict(zip(raw[::2], raw[1::2], strict=True))
    ids = [uuid.UUID(key_id) for key_id in pairs]
    timestamps = [datetime.fromisoformat(ts) for ts in pairs.values()]
    try:
        async with sessions() as session:
            await session.execute(_BATCH_UPDATE_LAST_USED, {"ids": ids, "timestamps": timestamps})
            await session.commit()
    except Exception:
        # Put timestamps back so a transient DB error does not drop them.
        try:
            for key_id, ts in pairs.items():
                await redis.hset(_LAST_USED_HASH, key_id, ts)
        except RedisError:
            pass
        raise
    return len(ids)
