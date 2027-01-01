"""Claiming work from the queue, and recovering work whose worker died.

The ``deliveries`` table is the queue. Many worker processes poll it at once, so
two things must hold:

* **No delivery is taken by two workers.** ``FOR UPDATE SKIP LOCKED`` makes each
  worker lock the rows it selects and silently skip rows another worker has
  already locked, so concurrent claims never overlap and never wait on each other.
* **No delivery is lost if a worker crashes.** A claim is a lease
  (``locked_until``), not a permanent mark. A crashed worker simply stops
  renewing; once the lease expires, ``sweep_expired`` puts the delivery back.

The claim commits immediately. The HTTP call happens afterwards with no
transaction open, so a slow receiver never holds a database connection.
"""

import uuid
from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Advisory lock key for coordinating lease sweeps across multiple workers.
_SWEEP_LOCK_KEY = 0x57EE_9001

# Deliveries for paused/disabled, throttled, or cooling-down open-breaker endpoints
# are left in the queue without being claimed. Recovering endpoints (open past
# cooldown, or half-open past probe timeout) yield at most one probe delivery per
# endpoint, capped globally at :max_probes per batch, and eligible deliveries are
# interleaved fairly across organisations and endpoints.
_CLAIM = text(
    """
    WITH eligible_endpoints AS (
        SELECT e.id,
               e.org_id,
               e.breaker_state,
               e.rate_limit_per_sec,
               head.oldest_due,
               row_number() OVER (
                   PARTITION BY e.org_id
                   ORDER BY head.oldest_due, e.id
               ) AS ep_org_turn
        FROM endpoints e
        CROSS JOIN LATERAL (
            SELECT d.next_attempt_at AS oldest_due
            FROM deliveries d
            WHERE d.endpoint_id = e.id
              AND d.status IN ('pending', 'retrying')
              AND d.next_attempt_at <= now()
            ORDER BY d.next_attempt_at, d.id
            LIMIT 1
        ) head
        WHERE e.status = 'active'
          AND e.deleted_at IS NULL
          AND (e.throttled_until IS NULL OR e.throttled_until <= now())
          AND (
              e.breaker_state = 'closed'
              OR (
                  e.breaker_state = 'open'
                  AND (
                      e.breaker_opened_at IS NULL
                      OR e.breaker_opened_at
                         + make_interval(secs => :breaker_cooldown_seconds) <= now()
                  )
              )
              OR (
                  e.breaker_state = 'half_open'
                  AND (
                      e.breaker_opened_at IS NULL
                      OR e.breaker_opened_at
                         + make_interval(secs => :probe_timeout_seconds) <= now()
                  )
              )
          )
    ),
    probe_limited_endpoints AS (
        SELECT id,
               org_id,
               breaker_state,
               rate_limit_per_sec,
               oldest_due,
               ep_org_turn,
               CASE
                   WHEN breaker_state <> 'closed'
                   THEN row_number() OVER (
                       PARTITION BY (breaker_state <> 'closed')
                       ORDER BY ep_org_turn, oldest_due, id
                   )
                   ELSE 0
               END AS probe_rank
        FROM eligible_endpoints
    ),
    selected_endpoints AS (
        SELECT id, org_id, breaker_state, rate_limit_per_sec, ep_org_turn
        FROM probe_limited_endpoints
        WHERE breaker_state = 'closed' OR probe_rank <= :max_probes
        ORDER BY ep_org_turn, oldest_due, id
        LIMIT :endpoint_limit
    ),
    per_endpoint_candidates AS (
        SELECT d.id,
               d.org_id,
               d.endpoint_id,
               d.next_attempt_at,
               se.ep_org_turn,
               row_number() OVER (
                   PARTITION BY d.endpoint_id
                   ORDER BY d.next_attempt_at, d.id
               ) AS ep_row_num
        FROM selected_endpoints se
        CROSS JOIN LATERAL (
            SELECT d.id, d.org_id, d.endpoint_id, d.next_attempt_at
            FROM deliveries d
            WHERE d.endpoint_id = se.id
              AND d.status IN ('pending', 'retrying')
              AND d.next_attempt_at <= now()
            ORDER BY d.next_attempt_at, d.id
            LIMIT CASE
                WHEN se.breaker_state <> 'closed' THEN 1
                WHEN se.rate_limit_per_sec IS NOT NULL
                    THEN LEAST(se.rate_limit_per_sec, :candidate_cap)
                ELSE :candidate_cap
            END
        ) d
    ),
    fair_candidates AS MATERIALIZED (
        SELECT id,
               row_number() OVER (
                   PARTITION BY org_id
                   ORDER BY ep_row_num, ep_org_turn, next_attempt_at, id
               ) AS org_row_num,
               next_attempt_at
        FROM per_endpoint_candidates
    ),
    picked AS (
        SELECT d.id
        FROM fair_candidates fc
        JOIN deliveries d ON d.id = fc.id
        WHERE d.status IN ('pending', 'retrying')
          AND d.next_attempt_at <= now()
        ORDER BY fc.org_row_num, fc.next_attempt_at, fc.id
        LIMIT :limit
        FOR UPDATE OF d SKIP LOCKED
    )
    UPDATE deliveries d
    SET status = 'in_flight',
        locked_until = now() + make_interval(secs => :lock_seconds),
        locked_by = :worker_id,
        updated_at = now()
    FROM picked
    WHERE d.id = picked.id
    RETURNING d.id
    """
)

_SWEEP = text(
    """
    UPDATE deliveries
    SET status = CASE WHEN attempts > 0 THEN 'retrying' ELSE 'pending' END,
        locked_until = NULL,
        locked_by = NULL,
        next_attempt_at = now(),
        updated_at = now()
    WHERE status = 'in_flight' AND locked_until < now()
    RETURNING id
    """
)

_TRY_SWEEP_LOCK = text("SELECT pg_try_advisory_xact_lock(:key)")

_CLAIM_SWEEP_SLOT = text(
    """
    INSERT INTO scheduled_jobs (name, last_run_at)
    VALUES ('lease_sweep', now())
    ON CONFLICT (name) DO UPDATE
    SET last_run_at = now()
    WHERE scheduled_jobs.last_run_at IS NULL
       OR scheduled_jobs.last_run_at <= now() - make_interval(secs => :min_interval_seconds)
    RETURNING name
    """
)

_RENEW_LEASES = text(
    """
    UPDATE deliveries
    SET locked_until = now() + make_interval(secs => :lock_seconds),
        updated_at = now()
    WHERE id = ANY(:ids)
      AND status = 'in_flight'
      AND locked_by = :worker_id
    RETURNING id
    """
)


async def claim_due(
    sessions: async_sessionmaker[AsyncSession],
    *,
    worker_id: str,
    limit: int,
    lock_seconds: float,
    breaker_cooldown_seconds: int = 60,
    probe_timeout_seconds: float | None = None,
    max_probes: int = 5,
) -> list[uuid.UUID]:
    """Lease up to ``limit`` due deliveries to this worker in fair org/endpoint order."""
    if limit <= 0:
        return []
    probe_timeout = lock_seconds if probe_timeout_seconds is None else probe_timeout_seconds
    candidate_cap = max(limit * 4, 20)
    endpoint_limit = max(limit * 2, 100)
    async with sessions() as session:
        result = await session.execute(
            _CLAIM,
            {
                "worker_id": worker_id,
                "limit": limit,
                "lock_seconds": lock_seconds,
                "breaker_cooldown_seconds": breaker_cooldown_seconds,
                "probe_timeout_seconds": probe_timeout,
                "max_probes": max_probes,
                "candidate_cap": candidate_cap,
                "endpoint_limit": endpoint_limit,
            },
        )
        claimed = [row.id for row in result]
        await session.commit()
    return claimed


async def sweep_expired(sessions: async_sessionmaker[AsyncSession]) -> list[uuid.UUID]:
    """Return deliveries whose lease ran out (their worker died) to the queue.

    The dead worker may already have sent the request without recording it, so
    the receiver can see the message twice. That is the at-least-once guarantee:
    receivers deduplicate on ``webhook-id``.
    """
    async with sessions() as session:
        recovered = [row.id for row in await session.execute(_SWEEP)]
        await session.commit()
    return recovered


async def sweep_expired_if_due(
    sessions: async_sessionmaker[AsyncSession], *, min_interval: timedelta
) -> list[uuid.UUID]:
    """Run ``sweep_expired`` at most once per ``min_interval`` across all workers."""
    interval_seconds = max(min_interval.total_seconds(), 0.0)
    async with sessions() as session:
        locked = bool(await session.scalar(_TRY_SWEEP_LOCK, {"key": _SWEEP_LOCK_KEY}))
        if not locked:
            await session.rollback()
            return []
        slot = (
            await session.execute(_CLAIM_SWEEP_SLOT, {"min_interval_seconds": interval_seconds})
        ).first()
        if slot is None:
            await session.commit()
            return []
        recovered = [row.id for row in await session.execute(_SWEEP)]
        await session.commit()
    return recovered


async def renew_leases(
    sessions: async_sessionmaker[AsyncSession],
    *,
    delivery_ids: Sequence[uuid.UUID],
    worker_id: str,
    lock_seconds: float,
) -> list[uuid.UUID]:
    """Extend ``locked_until`` for active in-flight deliveries still held by ``worker_id``."""
    ids = list(delivery_ids)
    if not ids:
        return []
    async with sessions() as session:
        renewed = [
            row.id
            for row in await session.execute(
                _RENEW_LEASES,
                {"ids": ids, "worker_id": worker_id, "lock_seconds": lock_seconds},
            )
        ]
        await session.commit()
    return renewed
