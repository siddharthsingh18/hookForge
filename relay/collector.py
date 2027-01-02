"""Standalone Prometheus queue-metrics collector: ``python -m relay.collector``.

Running queue gauge queries in one dedicated collector prevents duplicated
database scrapes across multiple API workers and keeps per-process registries
free of duplicate cluster-wide gauges.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
from prometheus_client.metrics_core import CounterMetricFamily, GaugeMetricFamily
from sqlalchemy import text

from relay import __version__
from relay.api.metrics import authorize_metrics
from relay.core.config import Settings, get_settings
from relay.core.errors import register_exception_handlers
from relay.core.logging import configure_logging, get_logger
from relay.core.middleware import RequestContextMiddleware, TrustedProxyMiddleware
from relay.core.queue_collector import QueueSnapshot, QueueSnapshotCollector, fetch_queue_snapshot
from relay.db.session import create_engine

log = get_logger("relay.collector")


class _CollectorStatusCollector:
    def __init__(self, *, up: bool, errors: int) -> None:
        self._up = up
        self._errors = errors

    def collect(self) -> list[GaugeMetricFamily | CounterMetricFamily]:
        up_family = GaugeMetricFamily(
            "relay_collector_up",
            "Whether the latest queue snapshot query succeeded (1 = ok, 0 = error).",
        )
        up_family.add_metric([], 1.0 if self._up else 0.0)
        errors_family = CounterMetricFamily(
            "relay_collector_scrape_errors",
            "Total failed queue snapshot refreshes in the collector.",
        )
        errors_family.add_metric([], float(self._errors))
        return [up_family, errors_family]


def create_collector_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings, application_name="relay-collector")
        app.state.settings = settings
        app.state.engine = engine
        app.state.snapshot = None
        app.state.snapshot_at = 0.0
        app.state.scrape_errors = 0
        app.state.lock = asyncio.Lock()
        log.info("collector.started", version=__version__, port=settings.collector_port)
        try:
            yield
        finally:
            await engine.dispose()
            log.info("collector.stopped")

    app = FastAPI(
        title="hookForge Queue Collector",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    register_exception_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(TrustedProxyMiddleware, trusted_cidrs=settings.trusted_proxy_cidrs)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz() -> Response:
        try:
            async with app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return Response(content='{"status":"ready"}', media_type="application/json")
        except Exception as exc:
            log.warning("collector.not_ready", error=type(exc).__name__)
            return Response(
                content='{"status":"not_ready"}',
                status_code=503,
                media_type="application/json",
            )

    @app.get("/metrics", include_in_schema=False)
    async def collector_metrics(request: Request) -> Response:
        authorize_metrics(request, settings)
        up = True
        async with app.state.lock:
            now = time.monotonic()
            cached: QueueSnapshot | None = app.state.snapshot
            fresh = cached is not None and (
                now - app.state.snapshot_at < settings.collector_cache_seconds
            )
            if not fresh:
                try:
                    cached = await fetch_queue_snapshot(app.state.engine)
                    app.state.snapshot = cached
                    app.state.snapshot_at = now
                except Exception as exc:
                    up = False
                    app.state.scrape_errors += 1
                    log.warning("collector.snapshot_failed", error=type(exc).__name__)

        registry = CollectorRegistry(auto_describe=False)
        registry.register(_CollectorStatusCollector(up=up, errors=app.state.scrape_errors))
        if cached is not None:
            registry.register(QueueSnapshotCollector(cached))
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    uvicorn.run(
        create_collector_app(settings),
        host=settings.collector_host,
        port=settings.collector_port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
