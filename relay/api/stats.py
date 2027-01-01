"""Activity numbers for the dashboard's overview page."""

import uuid
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from relay.api.deps import OrgDep, RedisDep, SessionDep, SettingsDep, utc_now
from relay.core.logging import get_logger
from relay.services import stats as stats_service

router = APIRouter(prefix="/stats", tags=["stats"])
log = get_logger("relay.stats")


class BucketOut(BaseModel):
    start: datetime = Field(description="Start of the hour this bucket covers.")
    succeeded: int = Field(description="Attempts that were accepted (2xx).")
    failed: int = Field(description="Attempts that failed, for any reason.")
    p95_ms: int | None = Field(description="95th-percentile attempt duration; null when idle.")


class EndpointSeriesOut(BaseModel):
    endpoint_id: uuid.UUID
    succeeded: list[int] = Field(description="One value per bucket, oldest first.")
    failed: list[int]


class OverviewOut(BaseModel):
    since: datetime
    buckets: list[BucketOut] = Field(description="24 hourly buckets, oldest first.")
    endpoints: list[EndpointSeriesOut] = Field(
        description="Per endpoint, the same buckets. Endpoints with no attempts are left out."
    )
    deliveries_by_status: dict[str, int] = Field(
        description="How many deliveries are in each state right now (all time)."
    )
    events: int = Field(description="Events received in the window.")
    attempts: int
    successes: int
    success_rate: float | None = Field(description="0 to 1; null when there were no attempts.")
    p95_ms: int | None


@router.get("/overview")
async def overview(
    context: OrgDep, session: SessionDep, redis: RedisDep, settings: SettingsDep
) -> OverviewOut:
    """Delivery activity over the last 24 hours, hour by hour."""
    cache_key = f"stats:overview:{context.org_id}"
    ttl = settings.stats_cache_ttl_seconds
    if ttl > 0:
        try:
            cached = await redis.get(cache_key)
            if cached is not None:
                return OverviewOut.model_validate_json(cached)
        except (RedisError, ValueError) as exc:
            log.warning("stats.cache_read_failed", error=type(exc).__name__)

    data = await stats_service.overview(session, context.org_id, now=utc_now())
    out = OverviewOut(
        since=data.since,
        buckets=[
            BucketOut(start=b.start, succeeded=b.succeeded, failed=b.failed, p95_ms=b.p95_ms)
            for b in data.buckets
        ],
        endpoints=[
            EndpointSeriesOut(endpoint_id=e.endpoint_id, succeeded=e.succeeded, failed=e.failed)
            for e in data.endpoints
        ],
        deliveries_by_status=data.deliveries_by_status,
        events=data.events,
        attempts=data.attempts,
        successes=data.successes,
        success_rate=data.successes / data.attempts if data.attempts else None,
        p95_ms=data.p95_ms,
    )
    if ttl > 0:
        try:
            await redis.set(cache_key, out.model_dump_json(), ex=ttl)
        except RedisError as exc:
            log.warning("stats.cache_write_failed", error=type(exc).__name__)
    return out
