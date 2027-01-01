"""``GET /metrics`` for Prometheus."""

import hmac
import ipaddress
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from prometheus_client.registry import Collector
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.api.deps import SettingsDep, get_engine
from relay.core import metrics
from relay.core.config import Settings
from relay.core.errors import AppError
from relay.core.logging import get_logger
from relay.core.queue_collector import QueueSnapshotCollector, fetch_queue_snapshot

router = APIRouter(tags=["health"])
log = get_logger("relay.metrics")


def authorize_metrics(request: Request, settings: Settings) -> None:
    if settings.metrics_auth_token is not None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        expected = settings.metrics_auth_token.get_secret_value()
        if (
            scheme.lower() != "bearer"
            or not token
            or not hmac.compare_digest(token.strip(), expected)
        ):
            raise AppError(
                401,
                "not_authenticated",
                "Metrics authentication required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return

    if settings.metrics_are_public:
        return

    client_host = request.client.host if request.client else None
    if client_host and settings.metrics_allow_networks:
        try:
            client_ip = ipaddress.ip_address(client_host)
            if any(client_ip in net for net in settings.metrics_allow_networks):
                return
        except ValueError:
            pass

    raise AppError(404, "not_found", "Not found.")


@router.get("/metrics", include_in_schema=False)
async def prometheus_metrics(
    request: Request,
    settings: SettingsDep,
    engine: Annotated[AsyncEngine, Depends(get_engine)],
) -> Response:
    authorize_metrics(request, settings)
    extra_collectors: list[Collector] = []
    if settings.metrics_should_include_queue_gauges:
        try:
            snapshot = await fetch_queue_snapshot(engine)
            extra_collectors.append(QueueSnapshotCollector(snapshot))
        except Exception as exc:
            # Keep serving the in-memory metrics even if the database is down: that
            # is exactly when someone will be looking at them.
            log.warning("metrics.queue_gauges_unavailable", error=type(exc).__name__)
    registry = metrics.build_scrape_registry(*extra_collectors)
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
