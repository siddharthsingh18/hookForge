"""Usage metering, monthly event & endpoint quotas, and per-plan lookup."""

import contextlib
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core.config import Settings
from relay.core.errors import AppError
from relay.core.logging import get_logger
from relay.db.models import Endpoint, Organization, UsageDaily
from relay.domain.enums import PlanTier
from relay.domain.plans import PlanLimits

log = get_logger("relay.usage")

_DIRTY_SET = "usage:dirty"
_USAGE_FIELDS = (
    "events_ingested",
    "deliveries_created",
    "deliveries_succeeded",
    "deliveries_failed",
    "attempts_made",
)

_RESERVE_QUOTA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local add = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if current + add > limit then
    return {0, current}
end
local updated = redis.call('INCRBY', KEYS[1], add)
return {1, updated}
"""

_RELEASE_QUOTA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    local val = tonumber(redis.call('GET', KEYS[1]) or '0')
    local dec = math.min(val, tonumber(ARGV[1]))
    if dec > 0 then
        redis.call('DECRBY', KEYS[1], dec)
    end
end
return 1
"""

_POP_HASH = """
local entries = redis.call('HGETALL', KEYS[1])
if #entries > 0 then
    redis.call('DEL', KEYS[1])
end
return entries
"""

_BATCH_UPSERT_USAGE = text(
    """
    INSERT INTO usage_daily (
        org_id,
        day,
        events_ingested,
        deliveries_created,
        deliveries_succeeded,
        deliveries_failed,
        attempts_made
    )
    SELECT v.org_id,
           v.day,
           v.events_ingested,
           v.deliveries_created,
           v.deliveries_succeeded,
           v.deliveries_failed,
           v.attempts_made
    FROM (
        SELECT unnest(CAST(:org_ids AS uuid[])) AS org_id,
               unnest(CAST(:days AS date[])) AS day,
               unnest(CAST(:events_ingested AS bigint[])) AS events_ingested,
               unnest(CAST(:deliveries_created AS bigint[])) AS deliveries_created,
               unnest(CAST(:deliveries_succeeded AS bigint[])) AS deliveries_succeeded,
               unnest(CAST(:deliveries_failed AS bigint[])) AS deliveries_failed,
               unnest(CAST(:attempts_made AS bigint[])) AS attempts_made
    ) AS v
    ON CONFLICT (org_id, day) DO UPDATE
    SET events_ingested = usage_daily.events_ingested + EXCLUDED.events_ingested,
        deliveries_created = usage_daily.deliveries_created + EXCLUDED.deliveries_created,
        deliveries_succeeded = usage_daily.deliveries_succeeded + EXCLUDED.deliveries_succeeded,
        deliveries_failed = usage_daily.deliveries_failed + EXCLUDED.deliveries_failed,
        attempts_made = usage_daily.attempts_made + EXCLUDED.attempts_made,
        updated_at = now()
    """
)


@dataclass(frozen=True, slots=True)
class MonthlyUsage:
    plan: PlanTier
    limits: PlanLimits
    period_start: date
    period_end: date
    events_ingested: int
    deliveries_created: int
    deliveries_succeeded: int
    deliveries_failed: int
    attempts_made: int
    active_endpoints: int


def _delta_key(day: date, org_id: uuid.UUID) -> str:
    return f"usage:delta:{day.isoformat()}|{org_id}"


def _quota_key(org_id: uuid.UUID, at: datetime) -> str:
    return f"quota:events:{org_id}:{at.astimezone(UTC).strftime('%Y-%m')}"


def _plan_cache_key(org_id: uuid.UUID) -> str:
    return f"org:plan:{org_id}"


def _month_bounds(at: datetime) -> tuple[date, date]:
    day = at.astimezone(UTC).date()
    start = day.replace(day=1)
    end = date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)
    return start, end


async def get_org_limits(
    session: AsyncSession,
    org_id: uuid.UUID,
    settings: Settings,
    *,
    redis: Redis | None = None,
) -> PlanLimits:
    if redis is not None:
        try:
            cached = await redis.get(_plan_cache_key(org_id))
            if cached is not None:
                return settings.limits_for_plan(str(cached))
        except RedisError as exc:
            log.warning("usage.plan_cache_read_failed", error=type(exc).__name__)

    plan = await session.scalar(select(Organization.plan).where(Organization.id == org_id))
    tier = plan or PlanTier.FREE
    if redis is not None:
        try:
            await redis.set(_plan_cache_key(org_id), tier, ex=30)
        except RedisError as exc:
            log.warning("usage.plan_cache_write_failed", error=type(exc).__name__)
    return settings.limits_for_plan(tier)


async def invalidate_org_plan_cache(redis: Redis | None, org_id: uuid.UUID) -> None:
    if redis is None:
        return
    with contextlib.suppress(RedisError):
        await redis.delete(_plan_cache_key(org_id))


async def _db_month_totals(
    session: AsyncSession, org_id: uuid.UUID, start: date, end: date
) -> dict[str, int]:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(UsageDaily.events_ingested), 0),
                func.coalesce(func.sum(UsageDaily.deliveries_created), 0),
                func.coalesce(func.sum(UsageDaily.deliveries_succeeded), 0),
                func.coalesce(func.sum(UsageDaily.deliveries_failed), 0),
                func.coalesce(func.sum(UsageDaily.attempts_made), 0),
            ).where(
                UsageDaily.org_id == org_id,
                UsageDaily.day >= start,
                UsageDaily.day < end,
            )
        )
    ).one()
    return {
        "events_ingested": int(row[0]),
        "deliveries_created": int(row[1]),
        "deliveries_succeeded": int(row[2]),
        "deliveries_failed": int(row[3]),
        "attempts_made": int(row[4]),
    }


async def _redis_pending_month_totals(
    redis: Redis | None, org_id: uuid.UUID, start: date, up_to_day: date
) -> dict[str, int]:
    totals = dict.fromkeys(_USAGE_FIELDS, 0)
    if redis is None:
        return totals
    days: list[date] = []
    cur = start
    while cur <= up_to_day:
        days.append(cur)
        cur += timedelta(days=1)
    try:
        async with redis.pipeline(transaction=False) as pipe:
            for d in days:
                pipe.hgetall(_delta_key(d, org_id))
            hashes = await pipe.execute()
        for entry in hashes:
            for field in _USAGE_FIELDS:
                if field in entry:
                    totals[field] += int(entry[field])
    except RedisError as exc:
        log.warning("usage.redis_read_failed", error=type(exc).__name__)
    return totals


async def record_usage(
    redis: Redis | None,
    session: AsyncSession | None,
    *,
    org_id: uuid.UUID,
    at: datetime,
    events_ingested: int = 0,
    deliveries_created: int = 0,
    deliveries_succeeded: int = 0,
    deliveries_failed: int = 0,
    attempts_made: int = 0,
) -> bool:
    """Record usage counters via non-blocking Redis buffering with DB fallback.

    Returns ``True`` if written to Redis, ``False`` if written to ``session``.
    """
    deltas = {
        "events_ingested": events_ingested,
        "deliveries_created": deliveries_created,
        "deliveries_succeeded": deliveries_succeeded,
        "deliveries_failed": deliveries_failed,
        "attempts_made": attempts_made,
    }
    non_zero = {k: v for k, v in deltas.items() if v != 0}
    if not non_zero:
        return True

    day = at.astimezone(UTC).date()
    member = f"{day.isoformat()}|{org_id}"
    if redis is not None:
        try:
            key = f"usage:delta:{member}"
            async with redis.pipeline(transaction=True) as pipe:
                pipe.sadd(_DIRTY_SET, member)
                for field, amount in non_zero.items():
                    pipe.hincrby(key, field, amount)
                pipe.expire(key, 45 * 86400)
                await pipe.execute()
            return True
        except RedisError as exc:
            log.warning("usage.redis_buffer_failed", error=type(exc).__name__)

    if session is None:
        return True

    await session.execute(
        _BATCH_UPSERT_USAGE,
        {
            "org_ids": [org_id],
            "days": [day],
            "events_ingested": [events_ingested],
            "deliveries_created": [deliveries_created],
            "deliveries_succeeded": [deliveries_succeeded],
            "deliveries_failed": [deliveries_failed],
            "attempts_made": [attempts_made],
        },
    )
    return False


async def flush_usage(sessions: async_sessionmaker[AsyncSession], redis: Redis) -> int:
    """Persist buffered daily usage increments from Redis into ``usage_daily``."""
    try:
        members = cast(list[str], await redis.spop(_DIRTY_SET, 200))
    except RedisError as exc:
        log.warning("usage.flush_pop_failed", error=type(exc).__name__)
        return 0
    if not members:
        return 0

    popped: list[tuple[str, date, uuid.UUID, dict[str, int]]] = []
    try:
        script = redis.register_script(_POP_HASH)
        for member in members:
            raw_list = cast(list[str], await script(keys=[f"usage:delta:{member}"]))
            if not raw_list:
                continue
            day_str, _, org_str = member.partition("|")
            pairs = dict(zip(raw_list[::2], raw_list[1::2], strict=True))
            counts = {field: int(pairs.get(field, 0)) for field in _USAGE_FIELDS}
            if any(counts.values()):
                popped.append((member, date.fromisoformat(day_str), uuid.UUID(org_str), counts))
    except (RedisError, ValueError) as exc:
        log.warning("usage.flush_read_failed", error=type(exc).__name__)
        return 0

    if not popped:
        return 0

    try:
        async with sessions() as session:
            await session.execute(
                _BATCH_UPSERT_USAGE,
                {
                    "org_ids": [item[2] for item in popped],
                    "days": [item[1] for item in popped],
                    "events_ingested": [item[3]["events_ingested"] for item in popped],
                    "deliveries_created": [item[3]["deliveries_created"] for item in popped],
                    "deliveries_succeeded": [item[3]["deliveries_succeeded"] for item in popped],
                    "deliveries_failed": [item[3]["deliveries_failed"] for item in popped],
                    "attempts_made": [item[3]["attempts_made"] for item in popped],
                },
            )
            await session.commit()
    except Exception:
        # Restore popped increments on DB failure so no usage data is dropped.
        try:
            async with redis.pipeline(transaction=True) as pipe:
                for member, _day, _org_id, counts in popped:
                    pipe.sadd(_DIRTY_SET, member)
                    for field, amount in counts.items():
                        if amount:
                            pipe.hincrby(f"usage:delta:{member}", field, amount)
                await pipe.execute()
        except RedisError:
            pass
        raise
    return len(popped)


async def check_and_reserve_monthly_event_quota(
    redis: Redis | None,
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    limits: PlanLimits,
    count: int,
    now: datetime,
    enforce: bool = True,
) -> int:
    """Reserve ``count`` events against the monthly plan quota; returns reserved count."""
    if not enforce or limits.monthly_events <= 0 or count <= 0:
        return 0

    start, end = _month_bounds(now)
    qkey = _quota_key(org_id, now)
    month_ttl = max(
        int((datetime.combine(end, datetime.min.time(), UTC) - now).total_seconds()), 60
    )

    if redis is not None:
        try:
            exists = await redis.exists(qkey)
            if not exists:
                db_totals = await _db_month_totals(session, org_id, start, end)
                pending = await _redis_pending_month_totals(
                    redis, org_id, start, now.astimezone(UTC).date()
                )
                seed_value = db_totals["events_ingested"] + pending["events_ingested"]
                await redis.set(qkey, seed_value, ex=month_ttl + 86400, nx=True)

            script = redis.register_script(_RESERVE_QUOTA)
            allowed, used = cast(
                list[int], await script(keys=[qkey], args=[count, limits.monthly_events])
            )
            if not allowed:
                raise AppError(
                    429,
                    "monthly_quota_exceeded",
                    "Monthly event quota exceeded for this organisation's plan.",
                    {"plan": limits.tier.value, "limit": limits.monthly_events, "used": used},
                )
            return count
        except RedisError as exc:
            log.warning("usage.quota_redis_unavailable", error=type(exc).__name__)

    db_totals = await _db_month_totals(session, org_id, start, end)
    if db_totals["events_ingested"] + count > limits.monthly_events:
        raise AppError(
            429,
            "monthly_quota_exceeded",
            "Monthly event quota exceeded for this organisation's plan.",
            {
                "plan": limits.tier.value,
                "limit": limits.monthly_events,
                "used": db_totals["events_ingested"],
            },
        )
    return 0


async def release_monthly_event_quota(
    redis: Redis | None, *, org_id: uuid.UUID, count: int, now: datetime
) -> None:
    if redis is None or count <= 0:
        return
    try:
        script = redis.register_script(_RELEASE_QUOTA)
        await script(keys=[_quota_key(org_id, now)], args=[count])
    except RedisError:
        pass


async def check_endpoint_quota(
    session: AsyncSession, *, org_id: uuid.UUID, limits: PlanLimits, enforce: bool = True
) -> None:
    if not enforce or limits.max_endpoints <= 0:
        return
    active = int(
        await session.scalar(
            select(func.count())
            .select_from(Endpoint)
            .where(Endpoint.org_id == org_id, Endpoint.deleted_at.is_(None))
        )
        or 0
    )
    if active >= limits.max_endpoints:
        raise AppError(
            429,
            "endpoint_quota_exceeded",
            "Maximum active endpoints reached for this organisation's plan.",
            {"plan": limits.tier.value, "limit": limits.max_endpoints, "used": active},
        )


async def get_monthly_usage(
    session: AsyncSession,
    redis: Redis | None,
    *,
    org_id: uuid.UUID,
    settings: Settings,
    now: datetime,
) -> MonthlyUsage:
    limits = await get_org_limits(session, org_id, settings, redis=redis)
    start, end = _month_bounds(now)
    db_totals = await _db_month_totals(session, org_id, start, end)
    pending = await _redis_pending_month_totals(redis, org_id, start, now.astimezone(UTC).date())
    active_endpoints = int(
        await session.scalar(
            select(func.count())
            .select_from(Endpoint)
            .where(Endpoint.org_id == org_id, Endpoint.deleted_at.is_(None))
        )
        or 0
    )
    return MonthlyUsage(
        plan=limits.tier,
        limits=limits,
        period_start=start,
        period_end=end,
        events_ingested=db_totals["events_ingested"] + pending["events_ingested"],
        deliveries_created=db_totals["deliveries_created"] + pending["deliveries_created"],
        deliveries_succeeded=db_totals["deliveries_succeeded"] + pending["deliveries_succeeded"],
        deliveries_failed=db_totals["deliveries_failed"] + pending["deliveries_failed"],
        attempts_made=db_totals["attempts_made"] + pending["attempts_made"],
        active_endpoints=active_endpoints,
    )
