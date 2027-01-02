"""Deliver one claimed delivery: decide, send, record.

The work is split into three steps so that no database connection is ever held
while waiting on a customer's server:

1. **Prepare** (short transaction): load the delivery, ask the circuit breaker and
   the rate limiter whether we may send, fetch the signing secrets. If we may not
   send, the delivery is *postponed*: put back in the queue for later **without
   using up an attempt**. A broken or throttled endpoint must not burn retries.
2. **Send** (no transaction): SSRF check, sign, HTTP POST.
3. **Record** (short transaction): store the attempt, then move the delivery to
   succeeded, retrying (with backoff) or dead, and update the circuit breaker.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from opentelemetry.trace import SpanKind, Status, StatusCode
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import CursorResult, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay import __version__
from relay.core import metrics
from relay.core.crypto import DecryptionError, SecretBox
from relay.core.live import LivePublisher
from relay.core.logging import get_logger
from relay.core.telemetry import context_from, get_tracer
from relay.db.models import Attempt, Delivery, Endpoint, Event
from relay.domain.backoff import BackoffPolicy, parse_retry_after
from relay.domain.circuit_breaker import BreakerSnapshot, CircuitBreaker, PermissionKind
from relay.domain.enums import (
    BreakerState,
    DeliveryStatus,
    DisabledReason,
    EndpointStatus,
    ErrorKind,
)
from relay.domain.rate_limit import RateLimiter
from relay.domain.signing import Signer
from relay.domain.ssrf import (
    AddressPolicy,
    Resolver,
    SsrfError,
    UnresolvableHostError,
    resolve_and_check_all,
)
from relay.services import notifications, usage
from relay.services.endpoints import active_secrets
from relay.worker.sender import Sender, SendResult, clean_text, mask_headers

log = get_logger("relay.worker.deliver")

USER_AGENT = f"Relay/{__version__} (+webhook delivery)"

_TRUST_ALL = AddressPolicy(allow_private_networks=True)

# If another worker already started the probe, look again shortly.
_PROBE_RACE_DELAY = timedelta(seconds=5)

_POSTPONE = text(
    """
    UPDATE deliveries
    SET status = CASE WHEN attempts > 0 THEN 'retrying' ELSE 'pending' END,
        next_attempt_at = :next_attempt_at,
        locked_until = NULL,
        locked_by = NULL,
        updated_at = now()
    WHERE id = :id AND status = 'in_flight' AND locked_by = :worker_id
    """
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def build_body(event_id: uuid.UUID, event_type: str, created_at: datetime, payload: Any) -> bytes:
    """The exact bytes that are signed and sent. Built once, so what we sign is
    what we send."""
    envelope = {
        "id": str(event_id),
        "type": event_type,
        "timestamp": created_at.astimezone(UTC).isoformat(),
        "data": payload,
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode()


@dataclass(frozen=True, slots=True)
class _Job:
    """Everything needed to send, copied out of the database before the
    connection is released."""

    delivery_id: uuid.UUID
    endpoint_id: uuid.UUID
    url: str
    body: bytes
    message_id: str
    secrets: list[str]
    custom_headers: dict[str, str]
    org_id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    traceparent: str | None


class DeliveryProcessor:
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        sender: Sender,
        resolver: Resolver,
        address_policy: AddressPolicy,
        require_https: bool,
        secret_box: SecretBox,
        backoff: BackoffPolicy,
        breaker: CircuitBreaker,
        rate_limiter: RateLimiter,
        worker_id: str,
        trusted_url_prefix: str | None = None,
        only_trusted: bool = False,
        publisher: LivePublisher | None = None,
        redis: Redis | None = None,
        clock: Callable[[], datetime] = utc_now,
        auto_disable_hours: float = 72.0,
        auto_disable_max_failures: int = 0,
        alert_cooldown_seconds: int = 3600,
    ) -> None:
        # URLs under trusted_url_prefix are our own built-in receiver: they live
        # on our network on purpose, so the address policy does not apply.
        # only_trusted (public demo mode) refuses every other destination.
        self._trusted_url_prefix = trusted_url_prefix
        self._only_trusted = only_trusted
        self._publisher = publisher
        self._redis = redis
        self._sessions = sessions
        self._sender = sender
        self._resolver = resolver
        self._address_policy = address_policy
        self._require_https = require_https
        self._box = secret_box
        self._backoff = backoff
        self._breaker = breaker
        self._rate_limiter = rate_limiter
        self._worker_id = worker_id
        self._clock = clock
        self._auto_disable_hours = auto_disable_hours
        self._auto_disable_max_failures = auto_disable_max_failures
        self._alert_cooldown_seconds = alert_cooldown_seconds

    async def process(self, delivery_id: uuid.UUID) -> None:
        job = await self._prepare(delivery_id)
        if job is None:
            return
        # Continue the trace that began when the event was ingested. Every
        # attempt for this delivery, even one made hours later, joins that trace.
        with get_tracer().start_as_current_span(
            "relay.deliver",
            context=context_from(job.traceparent),
            kind=SpanKind.CONSUMER,
            attributes={
                "relay.delivery_id": str(job.delivery_id),
                "relay.event_id": str(job.event_id),
                "relay.event_type": job.event_type,
                "relay.endpoint_id": str(job.endpoint_id),
                "relay.org_id": str(job.org_id),
            },
        ) as span:
            started_at = self._clock()
            request_headers, result = await self._send(job, started_at)
            if result.status_code is not None:
                span.set_attribute("http.response.status_code", result.status_code)
            if not result.succeeded:
                span.set_attribute("relay.error_kind", str(result.error_kind))
                span.set_status(Status(StatusCode.ERROR, result.error_message))
            attempt_number = await self._record(job, started_at, request_headers, result)
            if attempt_number is not None:
                span.set_attribute("relay.attempt", attempt_number)

    # ------------------------------------------------------------------ prepare
    async def _prepare(self, delivery_id: uuid.UUID) -> _Job | None:
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(Delivery, Event, Endpoint)
                    .join(Event, Event.id == Delivery.event_id)
                    .join(Endpoint, Endpoint.id == Delivery.endpoint_id)
                    .where(Delivery.id == delivery_id)
                )
            ).first()
            if row is None:
                return None  # deleted after it was claimed
            delivery, event, endpoint = row
            if delivery.status != DeliveryStatus.IN_FLIGHT or delivery.locked_by != self._worker_id:
                # Our lease expired and the delivery was handed to someone else
                # (or already finished). Sending now would be a needless duplicate.
                log.warning("deliver.lease_lost", delivery_id=str(delivery_id))
                return None
            if endpoint.deleted_at is not None:
                await session.execute(
                    update(Delivery)
                    .where(Delivery.id == delivery_id, Delivery.locked_by == self._worker_id)
                    .values(
                        status=DeliveryStatus.DEAD,
                        locked_until=None,
                        locked_by=None,
                        last_error="endpoint deleted",
                    )
                )
                await session.commit()
                return None
            now = self._clock()
            if endpoint.status != EndpointStatus.ACTIVE:
                await self._postpone(
                    session, delivery_id, now + timedelta(seconds=30), reason="endpoint_inactive"
                )
                return None

            snapshot = BreakerSnapshot(
                BreakerState(endpoint.breaker_state),
                endpoint.consecutive_failures,
                endpoint.breaker_opened_at,
            )
            permission = self._breaker.permission(snapshot, now)
            if permission.kind is PermissionKind.WAIT:
                await self._postpone(
                    session, delivery_id, permission.retry_at or now, reason="breaker_open"
                )
                return None

            if endpoint.rate_limit_per_sec is not None:
                wait = await self._rate_limit_wait(endpoint.id, endpoint.rate_limit_per_sec)
                if wait > 0:
                    retry_at = now + timedelta(seconds=wait)
                    await session.execute(
                        update(Endpoint)
                        .where(Endpoint.id == endpoint.id)
                        .values(
                            throttled_until=func.greatest(
                                func.coalesce(Endpoint.throttled_until, retry_at), retry_at
                            )
                        )
                    )
                    await self._postpone(session, delivery_id, retry_at, reason="rate_limit")
                    return None

            if permission.kind is PermissionKind.PROBE:
                # Only one delivery may be the probe. The WHERE clause makes this
                # a compare-and-swap: if another worker changed the breaker since
                # we read it, zero rows match and we step aside.
                probe = self._breaker.begin_probe(snapshot, now)
                started = cast(
                    CursorResult[Any],
                    await session.execute(
                        update(Endpoint)
                        .where(
                            Endpoint.id == endpoint.id,
                            Endpoint.breaker_state == snapshot.state,
                            Endpoint.breaker_opened_at.is_not_distinct_from(snapshot.changed_at),
                        )
                        .values(breaker_state=probe.state, breaker_opened_at=probe.changed_at)
                    ),
                )
                if started.rowcount == 0:
                    await session.rollback()
                    await self._postpone(
                        session, delivery_id, now + _PROBE_RACE_DELAY, reason="breaker_open"
                    )
                    return None
                await session.commit()

            try:
                secrets = await active_secrets(session, endpoint.id, self._box, now=now)
            except DecryptionError:
                log.error("deliver.secret_undecryptable", endpoint_id=str(endpoint.id))
                secrets = []

            return _Job(
                delivery_id=delivery.id,
                endpoint_id=endpoint.id,
                url=endpoint.url,
                body=(
                    event.raw_payload.encode("utf-8")
                    if event.raw_payload is not None
                    else build_body(event.id, event.type, event.created_at, event.payload)
                ),
                message_id=str(event.id),
                secrets=secrets,
                custom_headers={str(k): str(v) for k, v in (endpoint.custom_headers or {}).items()},
                org_id=delivery.org_id,
                event_id=event.id,
                event_type=event.type,
                traceparent=event.traceparent,
            )

    async def _rate_limit_wait(self, endpoint_id: uuid.UUID, rate: int) -> float:
        """Seconds to wait before this endpoint may be sent to (0 = go now)."""
        try:
            decision = await self._rate_limiter.acquire(
                f"endpoint:{endpoint_id}", rate=float(rate), capacity=float(rate)
            )
        except RedisError as exc:
            # Fail open: without Redis we deliver unthrottled rather than not at all.
            log.warning("deliver.rate_limiter_unavailable", error=type(exc).__name__)
            return 0.0
        return 0.0 if decision.allowed else max(decision.retry_after, 0.05)

    async def _postpone(
        self,
        session: AsyncSession,
        delivery_id: uuid.UUID,
        next_attempt_at: datetime,
        *,
        reason: str,
    ) -> None:
        """Back to the queue for later. ``attempts`` is deliberately untouched."""
        await session.execute(
            _POSTPONE,
            {"id": delivery_id, "worker_id": self._worker_id, "next_attempt_at": next_attempt_at},
        )
        await session.commit()
        metrics.DELIVERIES_POSTPONED.labels(reason=reason).inc()

    # --------------------------------------------------------------------- send
    async def _send(self, job: _Job, started_at: datetime) -> tuple[dict[str, str], SendResult]:
        headers = {
            **job.custom_headers,
            "content-type": "application/json",
            "user-agent": USER_AGENT,
        }
        if not job.secrets:
            return headers, SendResult(
                0,
                error_kind=ErrorKind.OTHER,
                error_message="the endpoint has no usable signing secret",
            )
        headers |= Signer(job.secrets).sign(job.message_id, started_at, job.body).as_dict()

        trusted = self._trusted_url_prefix is not None and job.url.startswith(
            self._trusted_url_prefix
        )
        if self._only_trusted and not trusted:
            return headers, SendResult(
                0,
                error_kind=ErrorKind.SSRF_BLOCKED,
                error_message="demo mode: deliveries only go to the built-in test receiver",
            )
        policy = _TRUST_ALL if trusted else self._address_policy
        try:
            targets = await resolve_and_check_all(
                job.url, policy, self._resolver, require_https=self._require_https and not trusted
            )
        except UnresolvableHostError as exc:
            return headers, SendResult(0, error_kind=ErrorKind.DNS, error_message=str(exc))
        except SsrfError as exc:
            # Refused before any connection was made.
            return headers, SendResult(0, error_kind=ErrorKind.SSRF_BLOCKED, error_message=str(exc))

        return headers, await self._sender.send_many(job.url, targets, headers, job.body)

    # ------------------------------------------------------------------- record
    async def _record(
        self, job: _Job, started_at: datetime, request_headers: dict[str, str], result: SendResult
    ) -> int | None:
        async with self._sessions() as session:
            # Healthy no-op successes (closed breaker with 0 failures) avoid
            # locking the endpoint row, so concurrent deliveries don't serialize
            # on it. Failures and non-healthy states always acquire the endpoint
            # row lock FIRST (endpoint -> delivery) to preserve lock ordering.
            endpoint: Endpoint | None = None
            lock_endpoint = not result.succeeded
            if not lock_endpoint:
                state_row = (
                    await session.execute(
                        select(
                            Endpoint.breaker_state,
                            Endpoint.consecutive_failures,
                            Endpoint.first_failed_at,
                        ).where(Endpoint.id == job.endpoint_id)
                    )
                ).first()
                if state_row is None:
                    return None  # deleted while we were sending
                lock_endpoint = (
                    state_row.breaker_state != BreakerState.CLOSED
                    or state_row.consecutive_failures > 0
                    or state_row.first_failed_at is not None
                )

            if lock_endpoint:
                endpoint = await session.scalar(
                    select(Endpoint).where(Endpoint.id == job.endpoint_id).with_for_update()
                )
                if endpoint is None:
                    return None  # deleted while we were sending

            delivery = await session.scalar(
                select(Delivery).where(Delivery.id == job.delivery_id).with_for_update()
            )
            if delivery is None:
                return None  # deleted while we were sending

            # Assign monotonic attempt_number only under Delivery FOR UPDATE so
            # overlapping workers across a lease expiry never collide on
            # (delivery_id, attempt_number).
            attempt_number = delivery.total_attempts + 1
            delivery.total_attempts = attempt_number

            now = self._clock()
            session.add(
                Attempt(
                    org_id=job.org_id,
                    delivery_id=delivery.id,
                    attempt_number=attempt_number,
                    started_at=started_at,
                    duration_ms=result.duration_ms,
                    status_code=result.status_code,
                    error_kind=result.error_kind,
                    response_snippet=result.response_snippet,
                    request_headers=mask_headers(request_headers),
                    response_headers=result.response_headers,
                )
            )

            # If our lease expired and the sweeper handed the delivery to another
            # worker, the attempt is still logged, but delivery/breaker state is theirs now.
            still_ours = (
                delivery.status == DeliveryStatus.IN_FLIGHT
                and delivery.locked_by == self._worker_id
            )
            if still_ours:
                self._apply_outcome(delivery, result, now)

            disabled_reason: str | None = None
            if endpoint is not None and still_ours:
                snapshot = BreakerSnapshot(
                    BreakerState(endpoint.breaker_state),
                    endpoint.consecutive_failures,
                    endpoint.breaker_opened_at,
                )
                updated = (
                    self._breaker.on_success(snapshot)
                    if result.succeeded
                    else self._breaker.on_failure(snapshot, now)
                )
                endpoint.breaker_state = updated.state
                endpoint.consecutive_failures = updated.consecutive_failures
                endpoint.breaker_opened_at = updated.changed_at
                if result.succeeded:
                    endpoint.first_failed_at = None
                elif endpoint.first_failed_at is None:
                    endpoint.first_failed_at = now

                if updated.state is BreakerState.OPEN and snapshot.state is not BreakerState.OPEN:
                    log.warning(
                        "breaker.opened",
                        endpoint_id=str(endpoint.id),
                        org_id=str(endpoint.org_id),
                        consecutive_failures=updated.consecutive_failures,
                    )
                    await notifications.enqueue_breaker_opened_alert(
                        session,
                        org_id=endpoint.org_id,
                        endpoint_id=endpoint.id,
                        endpoint_url=endpoint.url,
                        consecutive_failures=updated.consecutive_failures,
                        cooldown_seconds=self._alert_cooldown_seconds,
                        now=now,
                    )

                if (
                    not result.succeeded
                    and endpoint.deleted_at is None
                    and endpoint.status != EndpointStatus.DISABLED
                ):
                    disabled_reason = self._check_auto_disable_reason(endpoint, result, now)
                    if disabled_reason is not None:
                        endpoint.status = EndpointStatus.DISABLED
                        endpoint.disabled_at = now
                        endpoint.disabled_reason = disabled_reason
                        log.warning(
                            "endpoint.auto_disabled",
                            endpoint_id=str(endpoint.id),
                            org_id=str(endpoint.org_id),
                            reason=disabled_reason,
                        )
                        await notifications.enqueue_endpoint_disabled_alert(
                            session,
                            org_id=endpoint.org_id,
                            endpoint_id=endpoint.id,
                            endpoint_url=endpoint.url,
                            reason=disabled_reason,
                            now=now,
                        )

            if still_ours and delivery.status == DeliveryStatus.DEAD:
                await notifications.enqueue_dead_delivery_alert(
                    session,
                    org_id=job.org_id,
                    endpoint_id=job.endpoint_id,
                    endpoint_url=job.url,
                    delivery_id=delivery.id,
                    event_type=job.event_type,
                    error=delivery.last_error or "delivery exhausted retries",
                    cooldown_seconds=self._alert_cooldown_seconds,
                    now=now,
                )

            await session.commit()

        if disabled_reason is not None:
            metrics.ENDPOINTS_AUTO_DISABLED.labels(reason=disabled_reason).inc()

        succeeded_inc = 1 if (still_ours and delivery.status == DeliveryStatus.SUCCEEDED) else 0
        failed_inc = 1 if (still_ours and delivery.status == DeliveryStatus.DEAD) else 0
        if self._redis is not None:
            await usage.record_usage(
                self._redis,
                None,
                org_id=job.org_id,
                at=now,
                deliveries_succeeded=succeeded_inc,
                deliveries_failed=failed_inc,
                attempts_made=1,
            )

        metrics.DELIVERY_ATTEMPTS.labels(result=result.error_kind or "success").inc()
        metrics.DELIVERY_DURATION.observe(result.duration_ms / 1000)
        if still_ours and delivery.status in (DeliveryStatus.SUCCEEDED, DeliveryStatus.DEAD):
            metrics.DELIVERIES_FINISHED.labels(outcome=delivery.status).inc()

        if self._publisher is not None:
            await self._publisher.publish(
                job.org_id,
                {
                    "type": "delivery.attempt",
                    "delivery_id": str(job.delivery_id),
                    "event_id": str(job.event_id),
                    "event_type": job.event_type,
                    "endpoint_id": str(job.endpoint_id),
                    "status": delivery.status,
                    "attempt": attempt_number,
                    "status_code": result.status_code,
                    "error_kind": result.error_kind,
                    "duration_ms": result.duration_ms,
                    "at": now.isoformat(),
                },
            )

        log.info(
            "deliver.attempt",
            delivery_id=str(job.delivery_id),
            endpoint_id=str(job.endpoint_id),
            attempt=attempt_number,
            status_code=result.status_code,
            error_kind=result.error_kind,
            duration_ms=result.duration_ms,
            outcome=delivery.status,
        )
        return attempt_number

    def _check_auto_disable_reason(
        self, endpoint: Endpoint, result: SendResult, now: datetime
    ) -> DisabledReason | None:
        if result.status_code == 410:
            return DisabledReason.HTTP_410_GONE
        failures = endpoint.consecutive_failures
        if self._auto_disable_max_failures > 0 and failures >= self._auto_disable_max_failures:
            return DisabledReason.PROLONGED_FAILURE
        if (
            self._auto_disable_hours > 0
            and endpoint.first_failed_at is not None
            and failures >= self._breaker.config.failure_threshold
            and (now - endpoint.first_failed_at) >= timedelta(hours=self._auto_disable_hours)
        ):
            return DisabledReason.PROLONGED_FAILURE
        return None

    def _apply_outcome(self, delivery: Delivery, result: SendResult, now: datetime) -> None:
        delivery.attempts = job_attempts = delivery.attempts + 1
        delivery.locked_until = None
        delivery.locked_by = None

        if result.succeeded:
            delivery.status = DeliveryStatus.SUCCEEDED
            delivery.last_error = None
            return

        if result.status_code == 410:
            delivery.status = DeliveryStatus.DEAD
            delivery.last_error = "http_status: receiver returned 410 Gone; endpoint disabled"
            return

        delivery.last_error = clean_text(
            f"{result.error_kind}: {result.error_message or 'delivery failed'}", 1000
        )
        delay = self._backoff.next_delay(
            job_attempts, parse_retry_after(result.retry_after, now=now)
        )
        if delay is None:
            delivery.status = DeliveryStatus.DEAD  # out of attempts: dead-letter queue
        else:
            delivery.status = DeliveryStatus.RETRYING
            delivery.next_attempt_at = now + delay
