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

import hmac
import ipaddress
import json
import os
import socketserver
import threading
import wsgiref.simple_server
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Histogram,
    make_wsgi_app,
    multiprocess,
)
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIApplication

    from relay.core.config import Settings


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


def _ip_in_allow_networks(
    client_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    settings: "Settings",
) -> bool:
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [client_ip]
    if isinstance(client_ip, ipaddress.IPv6Address) and client_ip.ipv4_mapped is not None:
        candidates.append(client_ip.ipv4_mapped)
    return any(
        candidate in net for candidate in candidates for net in settings.metrics_allow_networks
    )


def metrics_access_decision(
    client_host: str | None,
    authorization: str | None,
    settings: "Settings",
) -> int | None:
    """Return ``None`` if metrics scraping is allowed, or HTTP error status (401/404).

    Enforces fail-closed access in production: if neither ``metrics_auth_token`` nor
    ``metrics_allow_cidrs`` is configured, requests receive ``404``. When both are
    configured, both CIDR allowlist and bearer authentication must succeed.
    """
    if settings.metrics_allow_networks:
        if not client_host:
            return 404
        try:
            client_ip = ipaddress.ip_address(client_host)
        except ValueError:
            return 404
        if not _ip_in_allow_networks(client_ip, settings):
            return 404

    if settings.metrics_auth_token is not None:
        scheme, _, token = (authorization or "").strip().partition(" ")
        expected = settings.metrics_auth_token.get_secret_value().strip()
        supplied = token.strip()
        if (
            scheme.lower() != "bearer"
            or not expected
            or not supplied
            or not hmac.compare_digest(supplied, expected)
        ):
            return 401
        return None

    if settings.metrics_allow_networks:
        return None

    if settings.metrics_are_public:
        return None

    return 404


def _wsgi_error(
    start_response: "StartResponse",
    status: int,
    code: str,
    message: str,
    *,
    extra_headers: list[tuple[str, str]] | None = None,
) -> list[bytes]:
    status_line = f"{status} {'Unauthorized' if status == 401 else 'Not Found'}"
    body = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
    headers = [
        ("Content-Type", "application/json"),
        ("Content-Length", str(len(body))),
        *(extra_headers or []),
    ]
    start_response(status_line, headers)
    return [body]


class _ThreadingMetricsServer(socketserver.ThreadingMixIn, wsgiref.simple_server.WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietMetricsHandler(wsgiref.simple_server.WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def make_protected_wsgi_metrics_app(
    registry: CollectorRegistry,
    settings: "Settings",
) -> "WSGIApplication":
    """Wrap Prometheus WSGI metrics output with fail-closed auth and CIDR checks."""
    prom_app = make_wsgi_app(registry)

    def app(environ: dict[str, Any], start_response: "StartResponse") -> Iterable[bytes]:
        path = environ.get("PATH_INFO", "/")
        if path not in ("/metrics", "/"):
            return _wsgi_error(start_response, 404, "not_found", "Not found.")

        decision = metrics_access_decision(
            environ.get("REMOTE_ADDR"),
            environ.get("HTTP_AUTHORIZATION"),
            settings,
        )
        if decision == 401:
            return _wsgi_error(
                start_response,
                401,
                "not_authenticated",
                "Metrics authentication required.",
                extra_headers=[("WWW-Authenticate", "Bearer")],
            )
        if decision is not None:
            return _wsgi_error(start_response, 404, "not_found", "Not found.")

        return cast("Iterable[bytes]", prom_app(environ, start_response))

    return app


def start_metrics_wsgi_server(
    port: int,
    settings: "Settings",
    *,
    host: str = "0.0.0.0",  # noqa: S104 - Prometheus scrapes worker across container network
) -> _ThreadingMetricsServer:
    """Start the worker Prometheus HTTP server in a daemon thread with fail-closed auth."""
    app = make_protected_wsgi_metrics_app(build_scrape_registry(), settings)
    server = _ThreadingMetricsServer((host, port), _QuietMetricsHandler)
    server.set_app(app)
    thread = threading.Thread(
        target=server.serve_forever,
        name="relay-worker-metrics",
        daemon=True,
    )
    thread.start()
    return server
