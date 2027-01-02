"""FastAPI application factory.

Run with: ``uvicorn --factory relay.main:create_app``
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from relay import __version__
from relay.api import (
    api_keys,
    audit_logs,
    auth,
    deliveries,
    endpoints,
    events,
    health,
    invitations,
    metrics,
    orgs,
    receivers,
    stats,
    stream,
)
from relay.core.config import Settings, get_settings
from relay.core.email import EmailSender, build_email_sender
from relay.core.errors import register_exception_handlers
from relay.core.logging import configure_logging, get_logger
from relay.core.metrics import mark_process_dead, prepare_multiproc_dir
from relay.core.middleware import RequestContextMiddleware, TrustedProxyMiddleware
from relay.core.redis import create_redis
from relay.core.telemetry import configure_tracing, instrument_app, instrument_engine
from relay.db.session import create_engine, create_session_factory
from relay.services import api_keys as api_key_service
from relay.services import usage as usage_service

log = get_logger("relay.api")


def create_app(
    settings: Settings | None = None, *, email_sender: EmailSender | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    # Built before startup so a bad key stops the process immediately.
    secret_box = settings.build_secret_box()
    sender = email_sender or build_email_sender(settings)
    tracer_provider = configure_tracing(settings, "relay-api")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        prepare_multiproc_dir(settings.prometheus_multiproc_dir)
        engine = create_engine(settings, application_name="relay-api")
        instrument_engine(engine)
        redis = create_redis(settings)
        app.state.settings = settings
        app.state.secret_box = secret_box
        app.state.email_sender = sender
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.redis = redis
        log.info("api.started", version=__version__, environment=settings.environment)
        try:
            yield
        finally:
            try:
                await api_key_service.flush_last_used_at(app.state.session_factory, redis)
            except Exception as exc:
                log.warning("api.last_used_flush_failed", error=type(exc).__name__)
            try:
                await usage_service.flush_usage(app.state.session_factory, redis)
            except Exception as exc:
                log.warning("api.usage_flush_failed", error=type(exc).__name__)
            await redis.aclose()
            await engine.dispose()
            mark_process_dead()
            if tracer_provider is not None:
                tracer_provider.shutdown()  # flush spans still in the buffer
            log.info("api.stopped")

    enable_docs = settings.docs_are_enabled
    app = FastAPI(
        title="hookForge",
        summary="Reliable, signed webhook delivery.",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if enable_docs else None,
        redoc_url="/redoc" if enable_docs else None,
        openapi_url="/openapi.json" if enable_docs else None,
    )
    register_exception_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Org-ID",
            "X-Request-ID",
        ],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(TrustedProxyMiddleware, trusted_cidrs=settings.trusted_proxy_cidrs)
    instrument_app(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(receivers.public_router)

    v1 = APIRouter(prefix="/v1")
    v1.include_router(auth.router)
    v1.include_router(orgs.router)
    v1.include_router(invitations.router)
    v1.include_router(api_keys.router)
    v1.include_router(audit_logs.router)
    v1.include_router(endpoints.router)
    v1.include_router(events.router)
    v1.include_router(deliveries.router)
    v1.include_router(receivers.router)
    v1.include_router(stats.router)
    v1.include_router(stream.router)
    app.include_router(v1)
    return app
