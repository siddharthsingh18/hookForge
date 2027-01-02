"""Endpoint management routes (dashboard)."""

import json
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from redis.exceptions import RedisError

from relay.api.deps import Actor as CallerActor
from relay.api.deps import (
    EndpointReadActorDep,
    EndpointWriteActorDep,
    RedisDep,
    SecretBoxDep,
    SessionDep,
    SettingsDep,
    utc_now,
)
from relay.core.logging import get_logger
from relay.domain.enums import BreakerState, EndpointStatus
from relay.domain.headers import InvalidCustomHeaderError, validate_custom_headers
from relay.domain.matching import ENDPOINT_EVENT_PATTERN, EVENT_TYPE_PATTERN
from relay.services import endpoints as endpoint_service
from relay.services import events as event_service
from relay.services import usage as usage_service
from relay.services.endpoints import Actor as ServiceActor

router = APIRouter(prefix="/endpoints", tags=["endpoints"])
log = get_logger("relay.endpoints")

EventType = Annotated[str, StringConstraints(pattern=EVENT_TYPE_PATTERN)]
EventPattern = Annotated[str, StringConstraints(pattern=ENDPOINT_EVENT_PATTERN)]
EventTypes = Annotated[list[EventPattern], Field(max_length=100)]
Url = Annotated[str, StringConstraints(min_length=1, max_length=2048, strip_whitespace=True)]
Description = Annotated[str, StringConstraints(max_length=500, strip_whitespace=True)]
RateLimit = Annotated[int, Field(ge=1, le=10_000)]


def _parse_custom_headers(headers: dict[str, str] | None) -> dict[str, str] | None:
    if headers is None:
        return None
    try:
        return validate_custom_headers(headers)
    except InvalidCustomHeaderError as exc:
        raise ValueError(str(exc)) from exc


class CreateEndpointRequest(BaseModel):
    url: Url
    description: Description = ""
    event_types: EventTypes = Field(
        default_factory=list,
        description="Event types (supports '*' wildcards). Empty means all.",
    )
    custom_headers: dict[str, str] = Field(default_factory=dict)
    rate_limit_per_sec: RateLimit | None = None

    def model_post_init(self, __context: object) -> None:
        cleaned = _parse_custom_headers(self.custom_headers)
        if cleaned is not None:
            self.custom_headers = cleaned


class UpdateEndpointRequest(BaseModel):
    """Send only the fields you want to change."""

    model_config = ConfigDict(extra="forbid")

    url: Url | None = None
    description: Description | None = None
    event_types: EventTypes | None = None
    custom_headers: dict[str, str] | None = None
    rate_limit_per_sec: RateLimit | None = None

    def model_post_init(self, __context: object) -> None:
        if self.custom_headers is not None:
            self.custom_headers = _parse_custom_headers(self.custom_headers)


class EndpointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    description: str
    event_types: list[str]
    custom_headers: dict[str, str] = Field(default_factory=dict)
    status: EndpointStatus
    rate_limit_per_sec: int | None
    breaker_state: BreakerState
    disabled_at: datetime | None = None
    disabled_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class EndpointCreated(EndpointOut):
    secret: str = Field(description="The signing secret. Shown once; store it now.")


class RotatedSecret(BaseModel):
    secret: str = Field(description="The new signing secret. Shown once; store it now.")
    previous_secret_expires_at: datetime


class TestEventSent(BaseModel):
    event_id: uuid.UUID


def _actor(context: CallerActor) -> ServiceActor:
    return ServiceActor(
        org_id=context.org_id, user_id=context.user_id, api_key_id=context.api_key_id
    )


@router.get("")
async def list_endpoints(context: EndpointReadActorDep, session: SessionDep) -> list[EndpointOut]:
    endpoints = await endpoint_service.list_endpoints(session, context.org_id)
    return [EndpointOut.model_validate(endpoint) for endpoint in endpoints]


@router.post("", status_code=201)
async def create_endpoint(
    body: CreateEndpointRequest,
    context: EndpointWriteActorDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    box: SecretBoxDep,
) -> EndpointCreated:
    limits = await usage_service.get_org_limits(session, context.org_id, settings, redis=redis)
    await usage_service.check_endpoint_quota(
        session,
        org_id=context.org_id,
        limits=limits,
        enforce=settings.enforce_plan_quotas,
    )
    endpoint, secret = await endpoint_service.create_endpoint(
        session,
        _actor(context),
        url=body.url,
        description=body.description,
        event_types=body.event_types,
        custom_headers=body.custom_headers,
        rate_limit_per_sec=body.rate_limit_per_sec,
        settings=settings,
        box=box,
        now=utc_now(),
    )
    return EndpointCreated(**EndpointOut.model_validate(endpoint).model_dump(), secret=secret)


class EndpointHealthOut(BaseModel):
    endpoint_id: uuid.UUID
    attempts: int
    successes: int
    success_rate: float | None = Field(description="0 to 1; null when there were no attempts.")
    p95_ms: int | None


# Declared before /{endpoint_id} so "health" is not read as an id.
@router.get("/health")
async def endpoint_health(
    context: EndpointReadActorDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> list[EndpointHealthOut]:
    """Success rate and p95 latency of each endpoint over the last 24 hours."""
    cache_key = f"stats:endpoint_health:{context.org_id}"
    ttl = settings.stats_cache_ttl_seconds
    if ttl > 0:
        try:
            cached = await redis.get(cache_key)
            if cached is not None:
                return [EndpointHealthOut.model_validate(item) for item in json.loads(cached)]
        except (RedisError, ValueError, TypeError) as exc:
            log.warning("endpoints.health_cache_read_failed", error=type(exc).__name__)

    health = await endpoint_service.endpoint_health(
        session, context.org_id, since=utc_now() - timedelta(hours=24)
    )
    out = [
        EndpointHealthOut(
            endpoint_id=item.endpoint_id,
            attempts=item.attempts,
            successes=item.successes,
            success_rate=item.success_rate,
            p95_ms=item.p95_ms,
        )
        for item in health
    ]
    if ttl > 0:
        try:
            await redis.set(
                cache_key,
                json.dumps([item.model_dump(mode="json") for item in out]),
                ex=ttl,
            )
        except RedisError as exc:
            log.warning("endpoints.health_cache_write_failed", error=type(exc).__name__)
    return out


@router.get("/{endpoint_id}")
async def get_endpoint(
    endpoint_id: uuid.UUID, context: EndpointReadActorDep, session: SessionDep
) -> EndpointOut:
    endpoint = await endpoint_service.get_endpoint(session, context.org_id, endpoint_id)
    return EndpointOut.model_validate(endpoint)


@router.patch("/{endpoint_id}")
async def update_endpoint(
    endpoint_id: uuid.UUID,
    body: UpdateEndpointRequest,
    context: EndpointWriteActorDep,
    session: SessionDep,
    settings: SettingsDep,
) -> EndpointOut:
    # exclude_unset: "field not sent" (leave alone) differs from "sent as null"
    # (clear it), which matters for rate_limit_per_sec.
    changes = body.model_dump(exclude_unset=True)
    for required in ("url", "description", "event_types", "custom_headers"):
        if required in changes and changes[required] is None:
            del changes[required]
    endpoint = await endpoint_service.update_endpoint(
        session, _actor(context), endpoint_id, changes, settings=settings
    )
    return EndpointOut.model_validate(endpoint)


@router.delete("/{endpoint_id}", status_code=204)
async def delete_endpoint(
    endpoint_id: uuid.UUID,
    context: EndpointWriteActorDep,
    session: SessionDep,
    redis: RedisDep,
) -> None:
    await endpoint_service.delete_endpoint(session, _actor(context), endpoint_id)
    try:
        await redis.delete(
            f"stats:overview:{context.org_id}",
            f"stats:endpoint_health:{context.org_id}",
        )
    except RedisError as exc:
        log.warning("endpoints.cache_invalidate_failed", error=type(exc).__name__)


@router.post("/{endpoint_id}/pause")
async def pause_endpoint(
    endpoint_id: uuid.UUID, context: EndpointWriteActorDep, session: SessionDep
) -> EndpointOut:
    """Stop sending to this endpoint. New events are still queued for it and are
    delivered after it is resumed."""
    endpoint = await endpoint_service.set_status(
        session, _actor(context), endpoint_id, EndpointStatus.PAUSED
    )
    return EndpointOut.model_validate(endpoint)


@router.post("/{endpoint_id}/resume")
@router.post("/{endpoint_id}/enable")
async def resume_endpoint(
    endpoint_id: uuid.UUID, context: EndpointWriteActorDep, session: SessionDep
) -> EndpointOut:
    """Re-enable or resume an endpoint, resetting breaker and auto-disable state."""
    endpoint = await endpoint_service.set_status(
        session, _actor(context), endpoint_id, EndpointStatus.ACTIVE
    )
    return EndpointOut.model_validate(endpoint)


@router.post("/{endpoint_id}/rotate-secret")
async def rotate_secret(
    endpoint_id: uuid.UUID,
    context: EndpointWriteActorDep,
    session: SessionDep,
    settings: SettingsDep,
    box: SecretBoxDep,
) -> RotatedSecret:
    """Get a new signing secret. The previous one keeps working until
    ``previous_secret_expires_at``; until then messages carry both signatures."""
    secret, expires_at = await endpoint_service.rotate_secret(
        session, _actor(context), endpoint_id, settings=settings, box=box, now=utc_now()
    )
    return RotatedSecret(secret=secret, previous_secret_expires_at=expires_at)


@router.post("/{endpoint_id}/test", status_code=202)
async def send_test_event(
    endpoint_id: uuid.UUID, context: EndpointWriteActorDep, session: SessionDep
) -> TestEventSent:
    """Queue a ``relay.test`` event for this endpoint only."""
    endpoint = await endpoint_service.get_endpoint(session, context.org_id, endpoint_id)
    result = await event_service.create_event(
        session,
        org_id=context.org_id,
        event_type=event_service.TEST_EVENT_TYPE,
        payload={
            "message": "This is a test event from hookForge.",
            "endpoint_id": str(endpoint.id),
        },
        idempotency_key=None,
        only_endpoint_id=endpoint.id,
    )
    return TestEventSent(event_id=result.event.id)
