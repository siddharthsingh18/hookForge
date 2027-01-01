"""Prometheus metrics and multiprocess registry helpers.

Counters and histograms live in the default process registry (backed by
``PROMETHEUS_MULTIPROC_DIR`` mmap shards when enabled across multiple workers).
Database-derived queue gauges live in a dedicated collector
(``relay.core.queue_collector``) rather than module-level globals so they are
reported cleanly by one collector instead of duplicated per process.

Labels are kept to small, fixed sets (result, route, status). Putting an endpoint
id or an organisation id in a label would create one time series per customer and
overwhelm Prometheus; per-customer detail belongs in the database and the logs.
"""

import os
from collections.abc import Iterable
from pathlib import Path

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram, multiprocess
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector


def multiproc_dir() -> str | None:
    """Return the configured Prometheus multiprocess directory path, if set."""
    raw = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not raw:
        return None
    stripped = raw.strip()
    return stripped or None


def prepare_multiproc_dir(path: str | None = None, *, clean: bool = False) -> Path | None:
    """Ensure the Prometheus multiprocess shard directory exists (optionally cleaning .db files)."""
    target = path or multiproc_dir()
    if not target:
        return None
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = target
    directory = Path(target)
    directory.mkdir(parents=True, exist_ok=True)
    if clean:
        for shard in directory.glob("*.db"):
            shard.unlink(missing_ok=True)
    return directory


# Ensure PROMETHEUS_MULTIPROC_DIR exists before module-level Counter/Histogram mmap init.
prepare_multiproc_dir()

# ---------------------------------------------------------------------- ingest
EVENTS_INGESTED = Counter(
    "relay_events_ingested",
    "Events accepted by POST /v1/events (idempotent replays are not counted).",
)

# -------------------------------------------------------------------- delivery
DELIVERY_ATTEMPTS = Counter(
    "relay_delivery_attempts",
    "Delivery attempts made, by result: success, or the kind of error.",
    ["result"],
)
DELIVERY_DURATION = Histogram(
    "relay_delivery_duration_seconds",
    "Time one delivery attempt took, from sending the request to reading the response.",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30),
)
DELIVERIES_FINISHED = Counter(
    "relay_deliveries_finished",
    "Deliveries that reached a final state: succeeded, or dead (out of attempts).",
    ["outcome"],
)
DELIVERIES_POSTPONED = Counter(
    "relay_deliveries_postponed",
    "Deliveries put back in the queue without using an attempt, by reason.",
    ["reason"],
)
LEASES_RECOVERED = Counter(
    "relay_leases_recovered",
    "Deliveries re-queued because the worker holding them stopped responding.",
)

# ---------------------------------------------------------------- housekeeping
EVENTS_PURGED = Counter(
    "relay_retention_events_deleted",
    "Events deleted by the retention job, with their deliveries and attempts.",
)
REFRESH_TOKENS_PURGED = Counter(
    "relay_retention_refresh_tokens_deleted",
    "Expired or revoked refresh tokens deleted by retention.",
)
INVITATIONS_PURGED = Counter(
    "relay_retention_invitations_deleted",
    "Expired, revoked or accepted invitations deleted by retention.",
)
AUDIT_LOGS_PURGED = Counter(
    "relay_retention_audit_logs_deleted",
    "Old audit log entries deleted by retention.",
)
EMAIL_OUTBOX_PURGED = Counter(
    "relay_retention_email_outbox_deleted",
    "Old sent or failed outbox emails deleted by retention.",
)
ENDPOINTS_AUTO_DISABLED = Counter(
    "relay_endpoints_auto_disabled",
    "Endpoints automatically disabled due to 410 Gone or prolonged failure.",
    ["reason"],
)
DEMO_RESETS = Counter(
    "relay_demo_resets",
    "Times the public demo's data was wiped and seeded again.",
)

# ------------------------------------------------------------------------ HTTP
HTTP_REQUESTS = Counter(
    "relay_http_requests",
    "API requests handled, by method, route template and status code.",
    ["method", "route", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "relay_http_request_duration_seconds",
    "Time the API took to answer, by method and route template.",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

QUEUE_STATUSES = ("pending", "retrying", "in_flight")


def mark_process_dead(pid: int | None = None) -> None:
    """Remove per-PID live gauge shards when a worker process shuts down."""
    path = multiproc_dir()
    if not path or not os.path.isdir(path):
        return
    multiprocess.mark_process_dead(pid or os.getpid(), path=path)  # type: ignore[no-untyped-call]


class _DelegatingCollector:
    """Expose samples from an existing registry inside a temporary scrape registry."""

    def __init__(self, source: CollectorRegistry) -> None:
        self._source = source

    def collect(self) -> Iterable[Metric]:
        return self._source.collect()


def build_scrape_registry(*extra_collectors: Collector) -> CollectorRegistry:
    """Build a registry for HTTP ``/metrics`` scrapes (multiprocess-aware)."""
    path = multiproc_dir()
    if path and os.path.isdir(path):
        registry = CollectorRegistry(auto_describe=False)
        multiprocess.MultiProcessCollector(registry, path=path)  # type: ignore[no-untyped-call]
        for collector in extra_collectors:
            registry.register(collector)
        return registry

    if not extra_collectors:
        return REGISTRY

    registry = CollectorRegistry(auto_describe=False)
    registry.register(_DelegatingCollector(REGISTRY))
    for collector in extra_collectors:
        registry.register(collector)
    return registry
