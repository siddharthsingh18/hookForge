"""Transactional notification outbox, flood deduplication, and async email dispatch."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core.email import EmailMessage, EmailSender
from relay.core.logging import get_logger
from relay.db.models import EmailOutbox, Membership, User
from relay.domain.enums import EmailOutboxStatus, Role

log = get_logger("relay.notifications")

_SCRUBBED_BODY = "[sent]"

_CLAIM_OUTBOX = text(
    """
    WITH picked AS (
        SELECT id
        FROM email_outbox
        WHERE status = 'pending' AND next_attempt_at <= :now
        ORDER BY next_attempt_at, id
        LIMIT :limit
        FOR UPDATE SKIP LOCKED
    )
    UPDATE email_outbox e
    SET attempts = e.attempts + 1,
        next_attempt_at = :lease_until
    FROM picked
    WHERE e.id = picked.id
    RETURNING e.id, e.to_email, e.subject, e.text_body, e.kind, e.scrub_after_send, e.attempts
    """
)

_CLAIM_ONE_OUTBOX = text(
    """
    UPDATE email_outbox
    SET attempts = attempts + 1,
        next_attempt_at = :lease_until
    WHERE id = :id AND status = 'pending' AND next_attempt_at <= :now
    RETURNING id, to_email, subject, text_body, kind, scrub_after_send, attempts
    """
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def enqueue_email(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    kind: str,
    dedup_key: str,
    to_email: str,
    subject: str,
    text_body: str,
    scrub_after_send: bool = False,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """Insert an email row in the current transaction; returns ``None`` if deduplicated."""
    values: dict[str, Any] = {
        "org_id": org_id,
        "kind": kind,
        "dedup_key": dedup_key[:255],
        "to_email": to_email.strip().lower(),
        "subject": subject[:300],
        "text_body": text_body,
        "scrub_after_send": scrub_after_send,
        "status": EmailOutboxStatus.PENDING,
    }
    if now is not None:
        values["next_attempt_at"] = now
    row = (
        await session.execute(
            pg_insert(EmailOutbox)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[EmailOutbox.dedup_key])
            .returning(EmailOutbox.id)
        )
    ).first()
    return cast(uuid.UUID, row.id) if row is not None else None


async def enqueue_invitation_email(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    invitation_id: uuid.UUID,
    organization_name: str,
    to_email: str,
    role: str,
    token: str,
    expires_at: datetime,
    frontend_base_url: str,
    now: datetime,
) -> uuid.UUID | None:
    url = f"{frontend_base_url.rstrip('/')}/invitations/{token}"
    return await enqueue_email(
        session,
        org_id=org_id,
        kind="team.invitation",
        dedup_key=f"invitation:{invitation_id}",
        to_email=to_email,
        subject=f"You have been invited to {organization_name} on hookForge",
        text_body=(
            f"You have been invited to join {organization_name} as {role}.\n\n"
            f"Accept your invitation at:\n{url}\n\n"
            f"This invitation expires at {expires_at.astimezone(UTC).isoformat()}."
        ),
        scrub_after_send=True,
        now=now,
    )


async def enqueue_org_owners_alert(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    kind: str,
    event_key: str,
    subject: str,
    text_body: str,
    cooldown_seconds: int,
    now: datetime,
) -> int:
    """Queue an alert for each owner of ``org_id``, deduplicated per cooldown bucket."""
    owners = list(
        await session.scalars(
            select(User.email)
            .join(Membership, Membership.user_id == User.id)
            .where(Membership.org_id == org_id, Membership.role == Role.OWNER)
        )
    )
    if not owners:
        return 0
    bucket = int(now.timestamp()) // cooldown_seconds if cooldown_seconds > 0 else 0
    queued = 0
    for email in owners:
        dedup = (
            f"{kind}:{event_key}:{bucket}:{email}"
            if cooldown_seconds > 0
            else f"{kind}:{event_key}:{uuid.uuid4()}:{email}"
        )
        inserted = await enqueue_email(
            session,
            org_id=org_id,
            kind=kind,
            dedup_key=dedup,
            to_email=email,
            subject=subject,
            text_body=text_body,
            now=now,
        )
        if inserted is not None:
            queued += 1
    return queued


async def enqueue_breaker_opened_alert(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    endpoint_id: uuid.UUID,
    endpoint_url: str,
    consecutive_failures: int,
    cooldown_seconds: int,
    now: datetime,
) -> int:
    return await enqueue_org_owners_alert(
        session,
        org_id=org_id,
        kind="endpoint.breaker_opened",
        event_key=str(endpoint_id),
        subject=f"Webhook endpoint circuit breaker opened ({endpoint_url[:60]})",
        text_body=(
            f"hookForge opened the circuit breaker for endpoint {endpoint_id} ({endpoint_url}) "
            f"after {consecutive_failures} consecutive failures.\n\n"
            "Deliveries are paused temporarily and will automatically probe recovery."
        ),
        cooldown_seconds=cooldown_seconds,
        now=now,
    )


async def enqueue_endpoint_disabled_alert(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    endpoint_id: uuid.UUID,
    endpoint_url: str,
    reason: str,
    now: datetime,
) -> int:
    # Include the second-level timestamp so disabling again after an explicit
    # re-enable triggers a new alert without duplicating retries in the same incident.
    return await enqueue_org_owners_alert(
        session,
        org_id=org_id,
        kind="endpoint.disabled",
        event_key=f"{endpoint_id}:{int(now.timestamp())}",
        subject=f"Webhook endpoint disabled ({endpoint_url[:60]})",
        text_body=(
            f"hookForge automatically disabled endpoint {endpoint_id} ({endpoint_url}).\n"
            f"Reason: {reason}.\n\n"
            "Fix the destination and re-enable the endpoint from the dashboard or API."
        ),
        cooldown_seconds=0 if reason == "http_410_gone" else 60,
        now=now,
    )


async def enqueue_dead_delivery_alert(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    endpoint_id: uuid.UUID,
    endpoint_url: str,
    delivery_id: uuid.UUID,
    event_type: str,
    error: str,
    cooldown_seconds: int,
    now: datetime,
) -> int:
    return await enqueue_org_owners_alert(
        session,
        org_id=org_id,
        kind="delivery.dead",
        event_key=str(endpoint_id),
        subject=f"Dead webhook deliveries for {endpoint_url[:60]}",
        text_body=(
            f"Delivery {delivery_id} (event {event_type}) to {endpoint_url} "
            f"moved to the dead-letter queue.\nError: {error}\n\n"
            "Further dead deliveries for this endpoint within the alert window "
            "are suppressed to prevent alert floods."
        ),
        cooldown_seconds=cooldown_seconds,
        now=now,
    )


async def _deliver_claimed_rows(
    sessions: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    rows: list[Any],
    *,
    max_attempts: int,
    now_fn: Callable[[], datetime],
) -> tuple[int, int]:
    sent = 0
    failed = 0
    for row in rows:
        send_now = now_fn()
        message = EmailMessage(
            to=row.to_email,
            subject=row.subject,
            text_body=row.text_body,
            tag=row.kind,
        )
        try:
            await sender.send(message)
        except Exception as exc:
            failed += 1
            retry_exhausted = int(row.attempts) >= max_attempts
            backoff = min(300, 15 * (2 ** max(int(row.attempts) - 1, 0)))
            async with sessions() as session:
                await session.execute(
                    update(EmailOutbox)
                    .where(EmailOutbox.id == row.id)
                    .values(
                        status=EmailOutboxStatus.FAILED
                        if retry_exhausted
                        else EmailOutboxStatus.PENDING,
                        next_attempt_at=send_now + timedelta(seconds=backoff),
                        last_error=type(exc).__name__,
                    )
                )
                await session.commit()
            log.warning(
                "email_outbox.send_failed",
                outbox_id=str(row.id),
                kind=row.kind,
                attempt=int(row.attempts),
                exhausted=retry_exhausted,
                error=type(exc).__name__,
            )
            continue

        sent += 1
        values: dict[str, Any] = {
            "status": EmailOutboxStatus.SENT,
            "sent_at": send_now,
            "last_error": None,
        }
        if row.scrub_after_send:
            values["text_body"] = _SCRUBBED_BODY
        async with sessions() as session:
            await session.execute(
                update(EmailOutbox).where(EmailOutbox.id == row.id).values(**values)
            )
            await session.commit()
    return sent, failed


async def dispatch_outbox_email(
    sessions: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    outbox_id: uuid.UUID,
    *,
    max_attempts: int = 5,
    clock: Callable[[], datetime] = _utc_now,
) -> bool:
    """Fast-path dispatch of one specific queued email row (e.g. from BackgroundTasks)."""
    now = clock()
    async with sessions() as session:
        rows = list(
            await session.execute(
                _CLAIM_ONE_OUTBOX,
                {
                    "id": outbox_id,
                    "now": now,
                    "lease_until": now + timedelta(seconds=60),
                },
            )
        )
        await session.commit()
    if not rows:
        return False
    sent, _ = await _deliver_claimed_rows(
        sessions, sender, rows, max_attempts=max_attempts, now_fn=clock
    )
    return sent == 1


async def flush_email_outbox(
    sessions: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    *,
    batch_size: int = 50,
    max_attempts: int = 5,
    clock: Callable[[], datetime] = _utc_now,
) -> tuple[int, int]:
    """Claim due pending outbox rows safely across workers and send them."""
    now = clock()
    async with sessions() as session:
        rows = list(
            await session.execute(
                _CLAIM_OUTBOX,
                {
                    "now": now,
                    "limit": batch_size,
                    "lease_until": now + timedelta(seconds=60),
                },
            )
        )
        await session.commit()
    if not rows:
        return 0, 0
    return await _deliver_claimed_rows(
        sessions, sender, rows, max_attempts=max_attempts, now_fn=clock
    )
