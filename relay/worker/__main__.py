"""Entry point: ``python -m relay.worker``."""

import asyncio
import contextlib
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core.config import Settings, get_settings
from relay.core.email import build_email_sender
from relay.core.live import LivePublisher
from relay.core.logging import configure_logging
from relay.core.metrics import (
    mark_process_dead,
    prepare_multiproc_dir,
    start_metrics_wsgi_server,
)
from relay.core.redis import create_redis
from relay.core.redis_rate_limit import RedisRateLimiter
from relay.core.telemetry import configure_tracing, instrument_engine, instrument_http_client
from relay.db.session import create_engine, create_session_factory
from relay.domain.backoff import ScheduleBackoff
from relay.domain.circuit_breaker import BreakerConfig, CircuitBreaker
from relay.domain.rate_limit import RateLimiter
from relay.domain.ssrf import AddressPolicy
from relay.services import usage
from relay.worker.deliver import DeliveryProcessor
from relay.worker.loop import DeliveryWorker, install_signal_handlers, new_worker_id
from relay.worker.maintenance import (
    ApiKeyUsageFlusher,
    EmailOutboxWorker,
    MaintenanceWorker,
    UsageFlusher,
)
from relay.worker.sender import Sender, system_resolver


def build_processor(
    settings: Settings,
    *,
    sessions: async_sessionmaker[AsyncSession],
    sender: Sender,
    rate_limiter: RateLimiter,
    worker_id: str,
    publisher: LivePublisher | None = None,
    redis: Redis | None = None,
) -> DeliveryProcessor:
    return DeliveryProcessor(
        sessions=sessions,
        sender=sender,
        resolver=system_resolver,
        address_policy=AddressPolicy(
            allow_private_networks=settings.endpoints_allow_private_networks
        ),
        require_https=settings.endpoints_must_use_https,
        secret_box=settings.build_secret_box(),
        backoff=ScheduleBackoff(settings.retry_schedule_seconds),
        breaker=CircuitBreaker(
            BreakerConfig(
                failure_threshold=settings.breaker_failure_threshold,
                cooldown=timedelta(seconds=settings.breaker_cooldown_seconds),
                probe_timeout=timedelta(seconds=settings.worker_lock_seconds),
            )
        ),
        rate_limiter=rate_limiter,
        worker_id=worker_id,
        trusted_url_prefix=settings.receiver_url_prefix,
        only_trusted=settings.delivery_only_to_receiver,
        publisher=publisher,
        redis=redis,
        auto_disable_hours=settings.endpoint_auto_disable_hours,
        auto_disable_max_failures=settings.endpoint_auto_disable_max_failures,
        alert_cooldown_seconds=settings.notification_alert_cooldown_seconds,
    )


async def _main(settings: Settings) -> None:
    tracer_provider = configure_tracing(settings, "relay-worker")
    engine = create_engine(settings, application_name="relay-worker")
    instrument_engine(engine)
    redis = create_redis(settings)
    sender = Sender(
        connect_timeout=settings.delivery_connect_timeout_seconds,
        total_timeout=settings.delivery_total_timeout_seconds,
        snippet_bytes=settings.delivery_response_snippet_bytes,
        max_keepalive_connections=settings.delivery_max_keepalive_connections,
        keepalive_expiry=settings.delivery_keepalive_expiry_seconds,
    )
    instrument_http_client(sender.client)
    sessions = create_session_factory(engine)
    worker_id = new_worker_id()
    processor = build_processor(
        settings,
        sessions=sessions,
        sender=sender,
        rate_limiter=RedisRateLimiter(redis),
        worker_id=worker_id,
        publisher=LivePublisher(redis),
        redis=redis,
    )
    worker = DeliveryWorker(
        sessions=sessions,
        process=processor.process,
        poll_interval=settings.worker_poll_interval_seconds,
        batch_size=settings.worker_batch_size,
        concurrency=settings.worker_concurrency,
        lock_seconds=settings.worker_lock_seconds,
        worker_id=worker_id,
        breaker_cooldown_seconds=settings.breaker_cooldown_seconds,
        max_probes=settings.worker_max_probes_per_batch,
        sweep_interval=settings.worker_sweep_interval_seconds,
    )
    # Retention and the demo reset, on a slow timer beside delivery.
    maintenance = MaintenanceWorker(
        sessions=sessions,
        settings=settings,
        box=settings.build_secret_box(),
        redis=redis,
    )
    usage_flusher = ApiKeyUsageFlusher(
        sessions=sessions,
        redis=redis,
        poll_interval=settings.api_key_last_used_flush_interval_seconds,
    )
    metering_flusher = UsageFlusher(
        sessions=sessions,
        redis=redis,
        poll_interval=settings.usage_flush_interval_seconds,
    )
    email_outbox_worker = EmailOutboxWorker(
        sessions=sessions,
        sender=build_email_sender(settings),
        poll_interval=settings.email_outbox_poll_interval_seconds,
        batch_size=settings.email_outbox_batch_size,
        max_attempts=settings.email_outbox_max_attempts,
    )
    metrics_server = None
    if settings.worker_metrics_port:
        prepare_multiproc_dir(settings.prometheus_multiproc_dir)
        # A tiny authenticated HTTP server on its own thread, for Prometheus to scrape.
        metrics_server = start_metrics_wsgi_server(settings.worker_metrics_port, settings)

    def stop() -> None:
        worker.request_stop()
        maintenance.request_stop()
        usage_flusher.request_stop()
        metering_flusher.request_stop()
        email_outbox_worker.request_stop()

    install_signal_handlers(stop)
    try:
        await asyncio.gather(
            worker.run(),
            maintenance.run(),
            usage_flusher.run(),
            metering_flusher.run(),
            email_outbox_worker.run(),
        )
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
        with contextlib.suppress(Exception):
            await usage.flush_usage(sessions, redis)
        await sender.aclose()
        await redis.aclose()
        await engine.dispose()
        mark_process_dead()
        if tracer_provider is not None:
            tracer_provider.shutdown()  # flush spans still in the buffer


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    asyncio.run(_main(settings))


if __name__ == "__main__":
    main()
