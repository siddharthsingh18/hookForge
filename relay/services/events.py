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
    DateTime,
    String,
    Uuid,
    bindparam,
    func,
    insert,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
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
from relay.domain.matching import event_subscribed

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


_EVENT_INSERT_CHUNK_SIZE = 1000
_DELIVERY_INSERT_CHUNK_SIZE = 5000

_BULK_INSERT_DELIVERIES = text(
    """
    INSERT INTO deliveries (org_id, event_id, endpoint_id, next_attempt_at)
    SELECT :org_id,
           u.event_id,
           u.endpoint_id,
           COALESCE(GREATEST(u.deliver_at, now()), now())
    FROM unnest(
        CAST(:event_ids AS uuid[]),
        CAST(:endpoint_ids AS uuid[]),
        CAST(:deliver_ats AS timestamptz[])
    ) AS u(event_id, endpoint_id, deliver_at)
    """
).bindparams(
    bindparam("org_id", type_=Uuid()),
    bindparam("event_ids", type_=ARRAY(Uuid())),
    bindparam("endpoint_ids", type_=ARRAY(Uuid())),
    bindparam("deliver_ats", type_=ARRAY(DateTime(timezone=True))),
)


@dataclass(frozen=True, slots=True)
class _BatchCandidate:
    idx: int
    event_id: uuid.UUID
    item: BatchEventInput


def _same_event_inputs(
    existing: Event,
    *,
    event_type: str,
    payload: dict[str, Any],
    raw_payload: str | None,
    deliver_at: datetime | None,
) -> bool:
    return (
        existing.type == event_type
        and existing.payload == payload
        and existing.raw_payload == raw_payload
        and existing.deliver_at == deliver_at
    )


def _event_from_inserted(
    *,
    event_id: uuid.UUID,
    org_id: uuid.UUID,
    item: BatchEventInput,
    traceparent: str | None,
    created_at: datetime,
) -> Event:
    return Event(
        id=event_id,
        org_id=org_id,
        type=item.event_type,
        payload=item.payload,
        raw_payload=item.raw_payload,
        deliver_at=item.deliver_at,
        idempotency_key=item.idempotency_key,
        traceparent=traceparent,
        created_at=created_at,
    )


async def _load_receiving_endpoints(
    session: AsyncSession, org_id: uuid.UUID
) -> list[tuple[uuid.UUID, tuple[str, ...]]]:
    rows = (
        await session.execute(
            select(Endpoint.id, Endpoint.event_types).where(
                Endpoint.org_id == org_id,
                Endpoint.deleted_at.is_(None),
                Endpoint.status.in_(_RECEIVING_STATUSES),
            )
        )
    ).all()
    return [(row.id, tuple(row.event_types or ())) for row in rows]


async def _bulk_insert_deliveries(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    rows: Sequence[tuple[uuid.UUID, uuid.UUID, datetime | None]],
) -> None:
    for start in range(0, len(rows), _DELIVERY_INSERT_CHUNK_SIZE):
        chunk = rows[start : start + _DELIVERY_INSERT_CHUNK_SIZE]
        await session.execute(
            _BULK_INSERT_DELIVERIES,
            {
                "org_id": org_id,
                "event_ids": [row[0] for row in chunk],
                "endpoint_ids": [row[1] for row in chunk],
                "deliver_ats": [row[2] for row in chunk],
            },
        )


async def _resolve_conflicting_keys(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    keys: Sequence[str],
) -> tuple[dict[str, Event], dict[uuid.UUID, int]]:
    existing_rows = list(
        await session.scalars(
            select(Event).where(Event.org_id == org_id, Event.idempotency_key.in_(keys))
        )
    )
    existing_by_key = {
        ev.idempotency_key: ev for ev in existing_rows if ev.idempotency_key is not None
    }
    if not existing_by_key:
        return {}, {}

    existing_ids = [ev.id for ev in existing_by_key.values()]
    counts_rows = (
        await session.execute(
            select(Delivery.event_id, func.count())
            .where(Delivery.event_id.in_(existing_ids))
            .group_by(Delivery.event_id)
        )
    ).all()
    delivery_counts = {row.event_id: int(row[1]) for row in counts_rows}
    return existing_by_key, delivery_counts


def _resolve_duplicate_against_event(
    item: BatchEventInput,
    canonical: Event,
    delivery_count: int,
) -> BatchItemOutcome:
    if not _same_event_inputs(
        canonical,
        event_type=item.event_type,
        payload=item.payload,
        raw_payload=item.raw_payload,
        deliver_at=item.deliver_at,
    ):
        return BatchItemOutcome(
            error=AppError(
                409,
                "idempotency_key_reused",
                "This Idempotency-Key was already used with a different event.",
                {"event_id": str(canonical.id)},
            )
        )
    return BatchItemOutcome(
        result=IngestResult(canonical, deliveries_created=delivery_count, replayed=True)
    )


async def _create_events_batch_bulk(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    items: Sequence[BatchEventInput | AppError],
    matched_endpoints: dict[int, list[uuid.UUID]],
) -> tuple[list[BatchItemOutcome], int]:
    """Fast O(1)-query batch ingest path when the batch cannot exceed the org queue cap."""
    outcomes: list[BatchItemOutcome | None] = [None] * len(items)
    traceparent = current_traceparent()

    keyed_first: dict[str, _BatchCandidate] = {}
    unkeyed: list[_BatchCandidate] = []
    duplicates: list[tuple[int, BatchEventInput, str]] = []

    for idx, item in enumerate(items):
        if isinstance(item, AppError):
            outcomes[idx] = BatchItemOutcome(error=item)
            continue
        if item.idempotency_key is None:
            unkeyed.append(_BatchCandidate(idx=idx, event_id=uuid.uuid4(), item=item))
        elif item.idempotency_key not in keyed_first:
            keyed_first[item.idempotency_key] = _BatchCandidate(
                idx=idx, event_id=uuid.uuid4(), item=item
            )
        else:
            duplicates.append((idx, item, item.idempotency_key))

    # Deterministic lock order on (org_id, idempotency_key) prevents multi-row deadlocks.
    candidates = [
        *[keyed_first[key] for key in sorted(keyed_first)],
        *unkeyed,
    ]
    inserted_at: dict[uuid.UUID, datetime] = {}
    for start in range(0, len(candidates), _EVENT_INSERT_CHUNK_SIZE):
        chunk = candidates[start : start + _EVENT_INSERT_CHUNK_SIZE]
        values = [
            {
                "id": cand.event_id,
                "org_id": org_id,
                "type": cand.item.event_type,
                "payload": cand.item.payload,
                "raw_payload": cand.item.raw_payload,
                "deliver_at": cand.item.deliver_at,
                "idempotency_key": cand.item.idempotency_key,
                "traceparent": traceparent,
            }
            for cand in chunk
        ]
        inserted_rows = (
            await session.execute(
                pg_insert(Event)
                .values(values)
                .on_conflict_do_nothing(index_elements=[Event.org_id, Event.idempotency_key])
                .returning(Event.id, Event.created_at)
            )
        ).all()
        for row in inserted_rows:
            inserted_at[row.id] = row.created_at

    created_count = 0
    canonical_by_key: dict[str, tuple[Event, int]] = {}
    delivery_rows: list[tuple[uuid.UUID, uuid.UUID, datetime | None]] = []
    conflicting_candidates: list[_BatchCandidate] = []

    for cand in candidates:
        created_ts = inserted_at.get(cand.event_id)
        if created_ts is not None:
            ep_ids = matched_endpoints[cand.idx]
            ev = _event_from_inserted(
                event_id=cand.event_id,
                org_id=org_id,
                item=cand.item,
                traceparent=traceparent,
                created_at=created_ts,
            )
            fanout = len(ep_ids)
            outcomes[cand.idx] = BatchItemOutcome(
                result=IngestResult(ev, deliveries_created=fanout, replayed=False)
            )
            created_count += 1
            if cand.item.idempotency_key is not None:
                canonical_by_key[cand.item.idempotency_key] = (ev, fanout)
            for ep_id in ep_ids:
                delivery_rows.append((ev.id, ep_id, cand.item.deliver_at))
        else:
            conflicting_candidates.append(cand)

    if conflicting_candidates:
        keys = [
            cand.item.idempotency_key
            for cand in conflicting_candidates
            if cand.item.idempotency_key is not None
        ]
        existing_by_key, delivery_counts = await _resolve_conflicting_keys(
            session, org_id=org_id, keys=keys
        )
        for cand in conflicting_candidates:
            key = cand.item.idempotency_key
            assert key is not None  # noqa: S101
            existing = existing_by_key.get(key)
            if existing is None:  # pragma: no cover - concurrent delete race
                outcomes[cand.idx] = BatchItemOutcome(
                    error=AppError(409, "idempotency_conflict", "Please retry the request.")
                )
                continue
            deliv_count = delivery_counts.get(existing.id, 0)
            canonical_by_key[key] = (existing, deliv_count)
            outcomes[cand.idx] = _resolve_duplicate_against_event(cand.item, existing, deliv_count)

    for dup_idx, dup_item, key in duplicates:
        resolved = canonical_by_key.get(key)
        if resolved is None:
            outcomes[dup_idx] = BatchItemOutcome(
                error=AppError(409, "idempotency_conflict", "Please retry the request.")
            )
            continue
        outcomes[dup_idx] = _resolve_duplicate_against_event(dup_item, resolved[0], resolved[1])

    if delivery_rows:
        await _bulk_insert_deliveries(session, org_id=org_id, rows=delivery_rows)

    return [out for out in outcomes if out is not None], created_count


async def _create_events_batch_near_cap(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    items: Sequence[BatchEventInput | AppError],
    matched_endpoints: dict[int, list[uuid.UUID]],
    max_queued_deliveries: int,
    queued_so_far: int,
) -> tuple[list[BatchItemOutcome], int]:
    """Per-item savepoint fallback when the batch approaches or exceeds max_queued_deliveries."""
    outcomes: list[BatchItemOutcome] = []
    created_count = 0
    for idx, item in enumerate(items):
        if isinstance(item, AppError):
            outcomes.append(BatchItemOutcome(error=item))
            continue
        matched_count = len(matched_endpoints[idx])
        if item.idempotency_key is None and (
            queued_so_far >= max_queued_deliveries
            or (matched_count > 0 and queued_so_far + matched_count > max_queued_deliveries)
        ):
            outcomes.append(
                BatchItemOutcome(
                    error=AppError(
                        429,
                        "queue_limit_exceeded",
                        "Too many deliveries are currently queued for this organisation.",
                        {"limit": max_queued_deliveries},
                    )
                )
            )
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
            queued_so_far += result.deliveries_created
        outcomes.append(BatchItemOutcome(result=result))
    return outcomes, created_count


async def create_events_batch(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    items: Sequence[BatchEventInput | AppError],
    max_queued_deliveries: int = 0,
) -> list[BatchItemOutcome]:
    """Ingest a batch of validated events or per-item errors using bulk SQL."""
    endpoints = await _load_receiving_endpoints(session, org_id)
    matched_endpoints: dict[int, list[uuid.UUID]] = {}
    worst_case_deliveries = 0
    has_valid_item = False
    for idx, item in enumerate(items):
        if isinstance(item, AppError):
            continue
        has_valid_item = True
        matched = [
            ep_id for ep_id, patterns in endpoints if event_subscribed(patterns, item.event_type)
        ]
        matched_endpoints[idx] = matched
        worst_case_deliveries += len(matched)

    if not has_valid_item:
        return [BatchItemOutcome(error=item) for item in items if isinstance(item, AppError)]

    queued_so_far = (
        await count_queued_deliveries_capped(session, org_id, max_queued_deliveries)
        if max_queued_deliveries > 0
        else 0
    )
    under_cap = max_queued_deliveries <= 0 or (
        queued_so_far < max_queued_deliveries
        and queued_so_far + worst_case_deliveries <= max_queued_deliveries
    )
    if under_cap:
        outcomes, created_count = await _create_events_batch_bulk(
            session,
            org_id=org_id,
            items=items,
            matched_endpoints=matched_endpoints,
        )
    else:
        outcomes, created_count = await _create_events_batch_near_cap(
            session,
            org_id=org_id,
            items=items,
            matched_endpoints=matched_endpoints,
            max_queued_deliveries=max_queued_deliveries,
            queued_so_far=queued_so_far,
        )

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
    if not _same_event_inputs(
        existing,
        event_type=event_type,
        payload=payload,
        raw_payload=raw_payload,
        deliver_at=deliver_at,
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
