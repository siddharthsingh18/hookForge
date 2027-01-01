"""Retention: delete old events, with their deliveries and attempts.

An event is deleted once it is older than the retention period AND none of its
deliveries is still on its way (pending, in flight or retrying). Deleting the
event removes its deliveries and attempts too (ON DELETE CASCADE).

Work is done in small batches, each in its own short transaction, so a large
backlog never holds locks for long or blocks the workers.

Concurrency. Two things could change an old delivery while we look at it:

* a person replaying a dead delivery, which sets it back to pending;
* a worker recording an attempt.

So each batch locks the candidate events (SKIP LOCKED: another worker running
retention at the same time takes different rows), then locks their deliveries
FOR UPDATE and reads their status *after* the lock is granted. A replay that
committed first is seen, and the event is kept. A replay that comes after waits
for us, then finds nothing to replay. Either way nothing a person asked for is
silently thrown away.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast

from prometheus_client import Counter
from sqlalchemy import CursorResult, TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core import metrics
from relay.core.logging import get_logger

log = get_logger("relay.retention")

# Deliveries in these states are still in progress: their event must stay.
_UNFINISHED = "('pending', 'in_flight', 'retrying')"

_PURGE_BATCH = text(
    f"""
    WITH candidates AS (
        SELECT e.id
        FROM events e
        WHERE e.created_at < :cutoff
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d
              WHERE d.event_id = e.id AND d.status IN {_UNFINISHED}
          )
        ORDER BY e.created_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    ),
    locked_deliveries AS (
        -- Lock, then read: FOR UPDATE returns each row as it is once the lock is
        -- ours, so a status changed by a transaction that just committed is seen.
        SELECT d.event_id, d.status
        FROM deliveries d
        WHERE d.event_id IN (SELECT id FROM candidates)
        FOR UPDATE
    )
    DELETE FROM events
    WHERE id IN (SELECT id FROM candidates)
      AND id NOT IN (
          SELECT event_id FROM locked_deliveries WHERE status IN {_UNFINISHED}
      )
    """  # noqa: S608 - the only interpolated value is the constant above
)

_PURGE_REFRESH_TOKENS = text(
    """
    DELETE FROM refresh_tokens
    WHERE id IN (
        SELECT id
        FROM refresh_tokens
        WHERE expires_at < :cutoff
           OR (revoked_at IS NOT NULL AND revoked_at < :cutoff)
        ORDER BY expires_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_INVITATIONS = text(
    """
    DELETE FROM invitations
    WHERE id IN (
        SELECT id
        FROM invitations
        WHERE expires_at < :cutoff
           OR (revoked_at IS NOT NULL AND revoked_at < :cutoff)
           OR (accepted_at IS NOT NULL AND accepted_at < :cutoff)
        ORDER BY expires_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_AUDIT_LOGS = text(
    """
    DELETE FROM audit_log
    WHERE id IN (
        SELECT id
        FROM audit_log
        WHERE at < :cutoff
        ORDER BY at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_BATCH_BY_PLAN = text(
    f"""
    WITH candidates AS (
        SELECT e.id
        FROM events e
        JOIN organizations o ON o.id = e.org_id
        WHERE e.created_at < CASE o.plan
            WHEN 'enterprise' THEN CAST(:enterprise_cutoff AS timestamptz)
            WHEN 'pro' THEN CAST(:pro_cutoff AS timestamptz)
            ELSE CAST(:free_cutoff AS timestamptz)
        END
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d
              WHERE d.event_id = e.id AND d.status IN {_UNFINISHED}
          )
        ORDER BY e.created_at
        LIMIT :batch_size
        FOR UPDATE OF e SKIP LOCKED
    ),
    locked_deliveries AS (
        SELECT d.event_id, d.status
        FROM deliveries d
        WHERE d.event_id IN (SELECT id FROM candidates)
        FOR UPDATE
    )
    DELETE FROM events
    WHERE id IN (SELECT id FROM candidates)
      AND id NOT IN (
          SELECT event_id FROM locked_deliveries WHERE status IN {_UNFINISHED}
      )
    """  # noqa: S608 - _UNFINISHED is a constant
)

_PURGE_AUDIT_LOGS_BY_PLAN = text(
    """
    DELETE FROM audit_log
    WHERE id IN (
        SELECT a.id
        FROM audit_log a
        JOIN organizations o ON o.id = a.org_id
        WHERE a.at < CASE o.plan
            WHEN 'enterprise' THEN CAST(:enterprise_cutoff AS timestamptz)
            WHEN 'pro' THEN CAST(:pro_cutoff AS timestamptz)
            ELSE CAST(:free_cutoff AS timestamptz)
        END
        ORDER BY a.at
        LIMIT :batch_size
        FOR UPDATE OF a SKIP LOCKED
    )
    """
)

_PURGE_REVOKED_ACCESS_TOKENS = text(
    """
    DELETE FROM revoked_access_tokens
    WHERE jti IN (
        SELECT jti
        FROM revoked_access_tokens
        WHERE expires_at < :cutoff
        ORDER BY expires_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_VERIFICATION_TOKENS = text(
    """
    DELETE FROM email_verification_tokens
    WHERE id IN (
        SELECT id
        FROM email_verification_tokens
        WHERE expires_at < :cutoff OR (used_at IS NOT NULL AND used_at < :cutoff)
        ORDER BY expires_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_PASSWORD_RESET_TOKENS = text(
    """
    DELETE FROM password_reset_tokens
    WHERE id IN (
        SELECT id
        FROM password_reset_tokens
        WHERE expires_at < :cutoff OR (used_at IS NOT NULL AND used_at < :cutoff)
        ORDER BY expires_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)

_PURGE_EMAIL_OUTBOX = text(
    """
    DELETE FROM email_outbox
    WHERE id IN (
        SELECT id
        FROM email_outbox
        WHERE status IN ('sent', 'failed') AND created_at < :cutoff
        ORDER BY created_at
        LIMIT :batch_size
        FOR UPDATE SKIP LOCKED
    )
    """
)


async def _run_purge_batch(
    session: AsyncSession, statement: TextClause, *, cutoff: datetime, batch_size: int
) -> int:
    result = cast(
        CursorResult[Any],
        await session.execute(statement, {"cutoff": cutoff, "batch_size": batch_size}),
    )
    await session.commit()
    return int(result.rowcount)


async def purge_batch(session: AsyncSession, *, cutoff: datetime, batch_size: int) -> int:
    """Delete at most ``batch_size`` old, finished events. Commits. Returns how many."""
    return await _run_purge_batch(session, _PURGE_BATCH, cutoff=cutoff, batch_size=batch_size)


async def _purge_in_batches(
    sessions: async_sessionmaker[AsyncSession],
    *,
    statement: TextClause,
    cutoff: datetime,
    batch_size: int,
    max_batches: int,
    counter: Counter,
    log_event: str,
    should_stop: Callable[[], bool] | None,
) -> int:
    total = 0
    for _ in range(max_batches):
        if should_stop is not None and should_stop():
            break
        async with sessions() as session:
            deleted = await _run_purge_batch(
                session, statement, cutoff=cutoff, batch_size=batch_size
            )
        total += deleted
        if deleted:
            counter.inc(deleted)
        if deleted < batch_size:
            break
    if total:
        log.info(log_event, count=total, cutoff=cutoff.isoformat())
    return total


async def purge_old_events(
    sessions: async_sessionmaker[AsyncSession],
    *,
    cutoff: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete every finished event created before ``cutoff``. Returns how many."""
    return await _purge_in_batches(
        sessions,
        statement=_PURGE_BATCH,
        cutoff=cutoff,
        batch_size=batch_size,
        max_batches=max_batches,
        counter=metrics.EVENTS_PURGED,
        log_event="retention.events_deleted",
        should_stop=should_stop,
    )


async def purge_expired_refresh_tokens(
    sessions: async_sessionmaker[AsyncSession],
    *,
    cutoff: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete refresh tokens expired or revoked before ``cutoff``."""
    return await _purge_in_batches(
        sessions,
        statement=_PURGE_REFRESH_TOKENS,
        cutoff=cutoff,
        batch_size=batch_size,
        max_batches=max_batches,
        counter=metrics.REFRESH_TOKENS_PURGED,
        log_event="retention.refresh_tokens_deleted",
        should_stop=should_stop,
    )


async def purge_old_invitations(
    sessions: async_sessionmaker[AsyncSession],
    *,
    cutoff: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete invitations expired, revoked, or accepted before ``cutoff``."""
    return await _purge_in_batches(
        sessions,
        statement=_PURGE_INVITATIONS,
        cutoff=cutoff,
        batch_size=batch_size,
        max_batches=max_batches,
        counter=metrics.INVITATIONS_PURGED,
        log_event="retention.invitations_deleted",
        should_stop=should_stop,
    )


async def purge_old_audit_logs(
    sessions: async_sessionmaker[AsyncSession],
    *,
    cutoff: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete audit log entries older than ``cutoff``."""
    return await _purge_in_batches(
        sessions,
        statement=_PURGE_AUDIT_LOGS,
        cutoff=cutoff,
        batch_size=batch_size,
        max_batches=max_batches,
        counter=metrics.AUDIT_LOGS_PURGED,
        log_event="retention.audit_logs_deleted",
        should_stop=should_stop,
    )


async def purge_expired_auth_tokens(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete expired revoked-JWT entries, email verification tokens, and reset tokens."""
    deleted = 0
    for statement, log_event in (
        (_PURGE_REVOKED_ACCESS_TOKENS, "retention.revoked_access_tokens_deleted"),
        (_PURGE_VERIFICATION_TOKENS, "retention.email_verification_tokens_deleted"),
        (_PURGE_PASSWORD_RESET_TOKENS, "retention.password_reset_tokens_deleted"),
    ):
        if should_stop is not None and should_stop():
            break
        subtotal = 0
        for _ in range(max_batches):
            if should_stop is not None and should_stop():
                break
            async with sessions() as session:
                removed = await _run_purge_batch(
                    session, statement, cutoff=now, batch_size=batch_size
                )
            subtotal += removed
            if removed < batch_size:
                break
        if subtotal:
            log.info(log_event, count=subtotal)
            deleted += subtotal
    return deleted


async def purge_old_events_by_plan(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    free_days: int,
    pro_days: int,
    enterprise_days: int,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete finished events exceeding each organisation's plan retention."""
    total = 0
    params = {
        "free_cutoff": now - timedelta(days=free_days),
        "pro_cutoff": now - timedelta(days=pro_days),
        "enterprise_cutoff": now - timedelta(days=enterprise_days),
        "batch_size": batch_size,
    }
    for _ in range(max_batches):
        if should_stop is not None and should_stop():
            break
        async with sessions() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(_PURGE_BATCH_BY_PLAN, params),
            )
            await session.commit()
            deleted = int(result.rowcount)
        total += deleted
        if deleted:
            metrics.EVENTS_PURGED.inc(deleted)
        if deleted < batch_size:
            break
    if total:
        log.info(
            "retention.events_deleted",
            count=total,
            free_days=free_days,
            pro_days=pro_days,
            enterprise_days=enterprise_days,
        )
    return total


async def purge_old_audit_logs_by_plan(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    free_days: int,
    pro_days: int,
    enterprise_days: int,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete audit log entries exceeding each organisation's plan retention."""
    total = 0
    params = {
        "free_cutoff": now - timedelta(days=free_days),
        "pro_cutoff": now - timedelta(days=pro_days),
        "enterprise_cutoff": now - timedelta(days=enterprise_days),
        "batch_size": batch_size,
    }
    for _ in range(max_batches):
        if should_stop is not None and should_stop():
            break
        async with sessions() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(_PURGE_AUDIT_LOGS_BY_PLAN, params),
            )
            await session.commit()
            deleted = int(result.rowcount)
        total += deleted
        if deleted:
            metrics.AUDIT_LOGS_PURGED.inc(deleted)
        if deleted < batch_size:
            break
    if total:
        log.info(
            "retention.audit_logs_deleted",
            count=total,
            free_days=free_days,
            pro_days=pro_days,
            enterprise_days=enterprise_days,
        )
    return total


async def purge_old_email_outbox(
    sessions: async_sessionmaker[AsyncSession],
    *,
    cutoff: datetime,
    batch_size: int,
    max_batches: int = 1000,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Delete sent/failed email outbox records older than ``cutoff``."""
    return await _purge_in_batches(
        sessions,
        statement=_PURGE_EMAIL_OUTBOX,
        cutoff=cutoff,
        batch_size=batch_size,
        max_batches=max_batches,
        counter=metrics.EMAIL_OUTBOX_PURGED,
        log_event="retention.email_outbox_deleted",
        should_stop=should_stop,
    )
