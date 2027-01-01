"""Event ingestion: the transactional outbox.

``create_event`` does two things in ONE database transaction:

1. insert the event,
2. insert one delivery row for every endpoint subscribed to that event type.

Either both are committed or neither is. There is no moment where an event is
saved but its deliveries are not queued, which is the classic way systems that
"save, then publish to a queue" lose messages when they crash in between.

Nothing here talks to a customer's server. Ingestion only writes rows; the workers
pick the deliveries up afterwards. So a slow or dead receiver can never slow down
the API.
"""

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import (
    CursorResult,
    String,
    bindparam,
    func,
    insert,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from relay.core import metrics
from relay.core.config import Settings
from relay.core.errors import AppError
from relay.core.logging import get_logger
from relay.core.redis_rate_limit import RedisRateLimiter
from relay.core.telemetry import current_traceparent
from relay.db.models import Delivery, Endpoint, Event
from relay.domain.enums import EndpointStatus

log = get_logger("relay.events")

TEST_EVENT_TYPE = "relay.test"

# Paused endpoints still get deliveries queued (they wait until resume), so
# pausing never loses events. Disabled endpoints get nothing.
_RECEIVING_STATUSES = (EndpointStatus.ACTIVE, EndpointStatus.PAUSED)

_COUNT_QUEUED_CAPPED = text(
    """
    SELECT count(*) FROM (
        SELECT 1
        FROM deliveries
        WHERE org_id = :org_id
          AND status IN ('pending', 'in_flight', 'retrying')
        LIMIT :cap
    ) AS capped
    """
)


@dataclass(frozen=True, slots=True)
class IngestResult:
    event: Event
    deliveries_created: int
    # True when this request repeated an Idempotency-Key and nothing new was stored.
    replayed: bool


@dataclass(frozen=True, slots=True)
class BatchEventInput:
    event_type: str
    payload: dict[str, Any]
    idempotency_key: str | None
    raw_payload: str | None = None
    deliver_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BatchItemOutcome:
    result: IngestResult | None = None
    error: AppError | None = None


async def count_queued_deliveries_capped(session: AsyncSession, org_id: uuid.UUID, cap: int) -> int:
    """Count queued deliveries for ``org_id`` up to ``cap`` using the (org_id, status) index."""
    if cap <= 0:
        return 0
    count = await session.scalar(_COUNT_QUEUED_CAPPED, {"org_id": org_id, "cap": cap})
    return int(count or 0)


async def enforce_ingest_rate_limits(
    redis: Redis,
    *,
    org_id: uuid.UUID,
    api_key_id: uuid.UUID,
    settings: Settings,
    key_rate_limit_per_sec: int | None = None,
    cost: float = 1.0,
) -> None:
    """Enforce per-key then per-org ingest token buckets in Redis (fail-open if Redis is down)."""
    checks: list[tuple[str, str, float]] = []
    key_rate = (
        float(key_rate_limit_per_sec)
        if key_rate_limit_per_sec is not None
        else settings.ingest_key_rate_limit_per_sec
    )
    if key_rate > 0:
        checks.append(("api_key", f"ingest:key:{api_key_id}", key_rate))
    if settings.ingest_org_rate_limit_per_sec > 0:
        checks.append(
            ("organization", f"ingest:org:{org_id}", settings.ingest_org_rate_limit_per_sec)
        )
    if not checks:
        return

    limiter = RedisRateLimiter(redis)
    for scope, key, rate in checks:
        if cost > rate:
            raise AppError(
                429,
                "rate_limited",
                "Batch size exceeds the per-second rate limit capacity.",
                {"scope": scope, "limit_per_sec": rate, "cost": cost},
                headers={"Retry-After": str(max(math.ceil(cost / rate), 1))},
            )
        try:
            decision = await limiter.acquire(key, rate=rate, capacity=rate, cost=cost)
        except RedisError as exc:
            log.warning("ingest.rate_limiter_unavailable", scope=scope, error=type(exc).__name__)
            return
        if not decision.allowed:
            retry_after = max(math.ceil(decision.retry_after), 1)
            raise AppError(
                429,
                "rate_limited",
                "Too many events sent. Please slow down and try again.",
                {"scope": scope, "retry_after_seconds": retry_after},
                headers={"Retry-After": str(retry_after)},
            )


async def _insert_event_in_tx(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None,
    raw_payload: str | None = None,
    deliver_at: datetime | None = None,
    only_endpoint_id: uuid.UUID | None = None,
    max_queued_deliveries: int = 0,
    queued_so_far: int | None = None,
    in_savepoint: bool = False,
) -> IngestResult:
    event_id = uuid.uuid4()
    traceparent = current_traceparent()

    # INSERT ... ON CONFLICT DO NOTHING: the unique index on
    # (org_id, idempotency_key) decides the winner. If another request with the
    # same key is mid-transaction, this statement waits for it, then inserts
    # nothing. A "SELECT first, then INSERT" would let both requests through.
    inserted = (
        await session.execute(
            pg_insert(Event)
            .values(
                id=event_id,
                org_id=org_id,
                type=event_type,
                payload=payload,
                raw_payload=raw_payload,
                deliver_at=deliver_at,
                idempotency_key=idempotency_key,
                traceparent=traceparent,
            )
            .on_conflict_do_nothing(index_elements=[Event.org_id, Event.idempotency_key])
            .returning(Event.id, Event.created_at)
        )
    ).first()

    if inserted is None:
        if not in_savepoint:
            await session.rollback()
        return await _replay(
            session, org_id, event_type, payload, raw_payload, deliver_at, idempotency_key
        )

    if max_queued_deliveries > 0:
        queued_now = (
            queued_so_far
            if queued_so_far is not None
            else await count_queued_deliveries_capped(session, org_id, max_queued_deliveries)
        )
        if queued_now >= max_queued_deliveries:
            raise AppError(
                429,
                "queue_limit_exceeded",
                "Too many deliveries are currently queued for this organisation.",
                {"limit": max_queued_deliveries},
            )
    else:
        queued_now = 0

    select_columns: list[Any] = [literal(org_id), literal(event_id), Endpoint.id]
    target_columns: list[Any] = [Delivery.org_id, Delivery.event_id, Delivery.endpoint_id]
    if deliver_at is not None:
        select_columns.append(func.greatest(literal(deliver_at), func.now()))
        target_columns.append(Delivery.next_attempt_at)

    subscribed = select(*select_columns).where(
        Endpoint.org_id == org_id,
        Endpoint.deleted_at.is_(None),
    )
    if only_endpoint_id is not None:
        subscribed = subscribed.where(Endpoint.id == only_endpoint_id)
    else:
        wildcard_match = text(
            """
            EXISTS (
                SELECT 1
                FROM unnest(endpoints.event_types) AS pat
                WHERE :et LIKE replace(
                    replace(replace(replace(pat, '!', '!!'), '%', '!%'), '_', '!_'),
                    '*',
                    '%'
                ) ESCAPE '!'
            )
            """
        ).bindparams(bindparam("et", value=event_type, type_=String()))
        subscribed = subscribed.where(
            Endpoint.status.in_(_RECEIVING_STATUSES),
            or_(
                func.cardinality(Endpoint.event_types) == 0,  # subscribed to everything
                wildcard_match,
            ),
        )
    # One INSERT ... SELECT: however many endpoints match, it is a single statement.
    queued = cast(
        CursorResult[Any],
        await session.execute(
            insert(Delivery).from_select(
                target_columns,
                subscribed,
                # Let Postgres generate each row's id. With Python-side defaults
                # SQLAlchemy would compute ONE uuid and reuse it for every row.
                include_defaults=False,
            )
        ),
    )

    if (
        max_queued_deliveries > 0
        and queued.rowcount > 0
        and queued_now + queued.rowcount > max_queued_deliveries
    ):
        raise AppError(
            429,
            "queue_limit_exceeded",
            "Too many deliveries are currently queued for this organisation.",
            {"limit": max_queued_deliveries},
        )

    event = Event(
        id=inserted.id,
        org_id=org_id,
        type=event_type,
        payload=payload,
        raw_payload=raw_payload,
        deliver_at=deliver_at,
        idempotency_key=idempotency_key,
        traceparent=traceparent,
        created_at=inserted.created_at,
    )
    return IngestResult(event, deliveries_created=queued.rowcount, replayed=False)


async def create_event(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str | None,
    raw_payload: str | None = None,
    deliver_at: datetime | None = None,
    only_endpoint_id: uuid.UUID | None = None,
    max_queued_deliveries: int = 0,
) -> IngestResult:
    """Store an event and queue its deliveries atomically.

    ``only_endpoint_id`` sends the event to that one endpoint regardless of its
    subscriptions; it is how "send test event" works.
    """
    try:
        result = await _insert_event_in_tx(
            session,
            org_id=org_id,
            event_type=event_type,
            payload=payload,
            idempotency_key=idempotency_key,
            raw_payload=raw_payload,
            deliver_at=deliver_at,
            only_endpoint_id=only_endpoint_id,
            max_queued_deliveries=max_queued_deliveries,
        )
    except Exception:
        await session.rollback()
        raise

    if not result.replayed:
        await session.commit()
        metrics.EVENTS_INGESTED.inc()
    return result


async def create_events_batch(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    items: Sequence[BatchEventInput | AppError],
    max_queued_deliveries: int = 0,
) -> list[BatchItemOutcome]:
    """Ingest a batch of validated events or per-item errors using savepoints."""
    outcomes: list[BatchItemOutcome] = []
    queued_so_far: int | None = (
        await count_queued_deliveries_capped(session, org_id, max_queued_deliveries)
        if max_queued_deliveries > 0
        else None
    )
    created_count = 0

    for item in items:
        if isinstance(item, AppError):
            outcomes.append(BatchItemOutcome(error=item))
            continue

        try:
            async with session.begin_nested():
                result = await _insert_event_in_tx(
                    session,
                    org_id=org_id,
                    event_type=item.event_type,
                    payload=item.payload,
                    idempotency_key=item.idempotency_key,
                    raw_payload=item.raw_payload,
                    deliver_at=item.deliver_at,
                    max_queued_deliveries=max_queued_deliveries,
                    queued_so_far=queued_so_far,
                    in_savepoint=True,
                )
        except AppError as exc:
            outcomes.append(BatchItemOutcome(error=exc))
            continue

        if not result.replayed:
            created_count += 1
            if queued_so_far is not None:
                queued_so_far += result.deliveries_created
        outcomes.append(BatchItemOutcome(result=result))

    await session.commit()
    if created_count:
        metrics.EVENTS_INGESTED.inc(created_count)
    return outcomes


async def _replay(
    session: AsyncSession,
    org_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    raw_payload: str | None,
    deliver_at: datetime | None,
    idempotency_key: str | None,
) -> IngestResult:
    existing = await session.scalar(
        select(Event).where(Event.org_id == org_id, Event.idempotency_key == idempotency_key)
    )
    if existing is None:  # pragma: no cover - the conflicting row was just deleted
        raise AppError(409, "idempotency_conflict", "Please retry the request.")

    # The same key must mean the same request. Reusing a key for different data
    # is a client bug; answering with the old event would hide it.
    if (
        existing.type != event_type
        or existing.payload != payload
        or existing.raw_payload != raw_payload
        or existing.deliver_at != deliver_at
    ):
        raise AppError(
            409,
            "idempotency_key_reused",
            "This Idempotency-Key was already used with a different event.",
            {"event_id": str(existing.id)},
        )
    deliveries = await session.scalar(
        select(func.count()).select_from(Delivery).where(Delivery.event_id == existing.id)
    )
    return IngestResult(existing, deliveries_created=int(deliveries or 0), replayed=True)


async def get_event(session: AsyncSession, org_id: uuid.UUID, event_id: uuid.UUID) -> Event:
    event = await session.scalar(select(Event).where(Event.id == event_id, Event.org_id == org_id))
    if event is None:
        raise AppError(404, "event_not_found", "No such event.")
    return event


def events_query(org_id: uuid.UUID, *, event_type: str | None, since: datetime | None) -> Any:
    query = select(Event).where(Event.org_id == org_id)
    if event_type is not None:
        query = query.where(Event.type == event_type)
    if since is not None:
        query = query.where(Event.created_at >= since)
    return query
