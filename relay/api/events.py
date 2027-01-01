"""Event ingestion (API key) and browsing (dashboard)."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from relay.api.deps import (
    EventsReadActorDep,
    EventsWriteKeyDep,
    RedisDep,
    SessionDep,
    SettingsDep,
)
from relay.api.endpoints import EventType
from relay.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Page, encode_cursor, newest_first
from relay.core.config import Settings
from relay.core.errors import AppError
from relay.db.models import Event
from relay.services import events as event_service
from relay.services import usage as usage_service
from relay.services.events import BatchEventInput

router = APIRouter(prefix="/events", tags=["events"])

IdempotencyKey = Annotated[
    str, StringConstraints(min_length=1, max_length=255, pattern=r"^[\x21-\x7e]+$")
]
_MAX_BATCH_BODY_BYTES = 10 * 1024 * 1024


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EventType = Field(examples=["order.paid"])
    payload: dict[str, Any] | None = Field(
        default=None, examples=[{"order_id": 42, "amount": 1999}]
    )
    raw_payload: str | None = Field(
        default=None, min_length=1, description="Optional raw UTF-8 body delivered verbatim."
    )
    deliver_at: datetime | None = Field(
        default=None, description="Optional scheduled delivery timestamp (UTC)."
    )

    @model_validator(mode="after")
    def _has_body(self) -> "EventIn":
        if self.payload is None and self.raw_payload is None:
            raise ValueError("Either 'payload' or 'raw_payload' must be provided.")
        if self.deliver_at is not None and self.deliver_at.tzinfo is None:
            raise ValueError("'deliver_at' must include a timezone offset.")
        return self


class EventAccepted(BaseModel):
    id: uuid.UUID
    type: str
    created_at: datetime
    deliveries: int = Field(description="How many endpoints this event is being delivered to.")


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    payload: dict[str, Any]
    raw_payload: str | None = None
    deliver_at: datetime | None = None
    idempotency_key: str | None
    created_at: datetime


class BatchEventItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EventType
    payload: dict[str, Any] | None = None
    raw_payload: str | None = Field(default=None, min_length=1)
    deliver_at: datetime | None = None
    idempotency_key: IdempotencyKey | None = None

    @model_validator(mode="after")
    def _has_body(self) -> "BatchEventItem":
        if self.payload is None and self.raw_payload is None:
            raise ValueError("Either 'payload' or 'raw_payload' must be provided.")
        if self.deliver_at is not None and self.deliver_at.tzinfo is None:
            raise ValueError("'deliver_at' must include a timezone offset.")
        return self


class BatchEventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[Any] = Field(min_length=1)


class BatchItemError(BaseModel):
    code: str
    message: str
    details: Any = None


class BatchItemResult(BaseModel):
    index: int
    status_code: int
    outcome: Literal["created", "replayed", "error"]
    event: EventAccepted | None = None
    error: BatchItemError | None = None


class BatchEventsResponse(BaseModel):
    created: int
    replayed: int
    failed: int
    results: list[BatchItemResult]


async def _read_body(request: Request, limit: int) -> bytes:
    """Read the body, refusing anything over ``limit`` without buffering it all."""
    too_large = AppError(
        413,
        "payload_too_large",
        f"The request body may be at most {limit} bytes.",
        {"limit": limit},
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:  # Content-Length was missing or lied
            raise too_large
    return bytes(body)


def _reject(
    message: str, error_type: str, *, loc: tuple[str | int, ...] = ("body", "payload")
) -> AppError:
    details = [{"loc": list(loc), "msg": message, "type": error_type}]
    return AppError(422, "validation_error", "The request is not valid.", details)


def _check_storable(
    payload: dict[str, Any] | None,
    raw_payload: str | None,
    deliver_at: datetime | None,
    settings: Settings,
    *,
    prefix: tuple[str | int, ...] = ("body",),
) -> None:
    """Refuse payloads that are valid for Python but not for JSON or PostgreSQL,
    oversized raw payloads, or deliver_at schedules beyond configured bounds."""
    if payload is not None:
        try:
            # allow_nan=False: Infinity and NaN (e.g. from 1e999) are not JSON.
            encoded = json.dumps(payload, allow_nan=False)
        except ValueError as exc:
            raise _reject(
                "The payload contains a number that is not valid JSON (Infinity or NaN).",
                "payload_not_finite",
                loc=(*prefix, "payload"),
            ) from exc
        if "\\u0000" in encoded:
            # PostgreSQL's jsonb cannot store the NUL character.
            raise _reject(
                "The payload must not contain NUL characters.",
                "payload_nul_character",
                loc=(*prefix, "payload"),
            )

    if raw_payload is not None:
        if "\x00" in raw_payload:
            raise _reject(
                "raw_payload must not contain NUL characters.",
                "payload_nul_character",
                loc=(*prefix, "raw_payload"),
            )
        if len(raw_payload.encode("utf-8")) > settings.max_event_bytes:
            raise _reject(
                f"raw_payload may be at most {settings.max_event_bytes} UTF-8 bytes.",
                "payload_too_large",
                loc=(*prefix, "raw_payload"),
            )

    if deliver_at is not None:
        max_future = datetime.now(UTC) + timedelta(days=settings.event_max_deliver_at_days)
        if deliver_at > max_future:
            raise _reject(
                f"deliver_at may be at most {settings.event_max_deliver_at_days} "
                "days in the future.",
                "deliver_at_too_far",
                loc=(*prefix, "deliver_at"),
            )


def _validation_error(
    exc: ValidationError, *, prefix: tuple[str | int, ...] = ("body",)
) -> AppError:
    details = [
        {"loc": [*prefix, *error["loc"]], "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_input=False, include_url=False, include_context=False)
    ]
    return AppError(422, "validation_error", "The request is not valid.", details)


def _parse_event(body: bytes, settings: Settings) -> EventIn:
    try:
        event = EventIn.model_validate_json(body)
        _check_storable(event.payload, event.raw_payload, event.deliver_at, settings)
        return event
    except ValidationError as exc:
        raise _validation_error(exc) from exc


def _parse_batch_item(raw: Any, index: int, settings: Settings) -> BatchEventInput | AppError:
    prefix: tuple[str | int, ...] = ("body", "items", index)
    try:
        item = BatchEventItem.model_validate(raw)
        _check_storable(
            item.payload,
            item.raw_payload,
            item.deliver_at,
            settings,
            prefix=prefix,
        )
        return BatchEventInput(
            event_type=item.type,
            payload=item.payload if item.payload is not None else {},
            idempotency_key=item.idempotency_key,
            raw_payload=item.raw_payload,
            deliver_at=item.deliver_at,
        )
    except AppError as exc:
        return exc
    except ValidationError as exc:
        return _validation_error(exc, prefix=prefix)


@router.post(
    "",
    status_code=201,
    responses={
        200: {"model": EventAccepted, "description": "Idempotency-Key repeated: original event"},
        409: {"description": "Idempotency-Key reused with a different event"},
        413: {"description": "Body larger than the limit"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": EventIn.model_json_schema()}},
        }
    },
)
async def ingest_event(
    request: Request,
    response: Response,
    context: EventsWriteKeyDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            min_length=1,
            max_length=255,
            pattern=r"^[\x21-\x7e]+$",
            description="Repeat a request safely: the same key returns the original event.",
        ),
    ] = None,
) -> EventAccepted:
    """Accept an event and queue it for delivery to every subscribed endpoint.

    Returns as soon as the event is stored. Delivery happens in the background.
    """
    event_in = _parse_event(await _read_body(request, settings.max_event_bytes), settings)
    await event_service.enforce_ingest_rate_limits(
        redis,
        org_id=context.org_id,
        api_key_id=context.api_key_id,
        settings=settings,
        key_rate_limit_per_sec=context.rate_limit_per_sec,
    )
    now = datetime.now(UTC)
    limits = await usage_service.get_org_limits(session, context.org_id, settings, redis=redis)
    reserved = await usage_service.check_and_reserve_monthly_event_quota(
        redis,
        session,
        org_id=context.org_id,
        limits=limits,
        count=1,
        now=now,
        enforce=settings.enforce_plan_quotas,
    )
    try:
        result = await event_service.create_event(
            session,
            org_id=context.org_id,
            event_type=event_in.type,
            payload=event_in.payload if event_in.payload is not None else {},
            raw_payload=event_in.raw_payload,
            deliver_at=event_in.deliver_at,
            idempotency_key=idempotency_key,
            max_queued_deliveries=settings.max_queued_deliveries_per_org,
        )
    except Exception:
        await usage_service.release_monthly_event_quota(
            redis, org_id=context.org_id, count=reserved, now=now
        )
        raise

    if result.replayed:
        await usage_service.release_monthly_event_quota(
            redis, org_id=context.org_id, count=reserved, now=now
        )
        response.status_code = 200
        response.headers["Idempotent-Replayed"] = "true"
    else:
        buffered = await usage_service.record_usage(
            redis,
            session,
            org_id=context.org_id,
            at=result.event.created_at,
            events_ingested=1,
            deliveries_created=result.deliveries_created,
        )
        if not buffered:
            await session.commit()
    return EventAccepted(
        id=result.event.id,
        type=result.event.type,
        created_at=result.event.created_at,
        deliveries=result.deliveries_created,
    )


@router.post(
    "/batch",
    status_code=200,
    responses={
        413: {"description": "Batch body larger than the limit"},
        429: {"description": "API key or organisation rate limit exceeded"},
    },
)
async def ingest_events_batch(
    request: Request,
    context: EventsWriteKeyDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> BatchEventsResponse:
    """Accept a batch of events with per-item idempotency and partial failure reporting."""
    limit = min(settings.max_event_bytes * settings.max_batch_events, _MAX_BATCH_BODY_BYTES)
    raw_body = await _read_body(request, limit)
    try:
        envelope = BatchEventEnvelope.model_validate_json(raw_body)
    except ValidationError as exc:
        raise _validation_error(exc) from exc

    if len(envelope.items) > settings.max_batch_events:
        raise AppError(
            422,
            "batch_too_large",
            f"A batch may contain at most {settings.max_batch_events} items.",
            {"max_items": settings.max_batch_events, "received": len(envelope.items)},
        )

    await event_service.enforce_ingest_rate_limits(
        redis,
        org_id=context.org_id,
        api_key_id=context.api_key_id,
        settings=settings,
        key_rate_limit_per_sec=context.rate_limit_per_sec,
        cost=float(len(envelope.items)),
    )

    parsed_items = [_parse_batch_item(raw, idx, settings) for idx, raw in enumerate(envelope.items)]
    candidate_count = sum(1 for item in parsed_items if isinstance(item, BatchEventInput))
    now = datetime.now(UTC)
    limits = await usage_service.get_org_limits(session, context.org_id, settings, redis=redis)
    reserved = await usage_service.check_and_reserve_monthly_event_quota(
        redis,
        session,
        org_id=context.org_id,
        limits=limits,
        count=candidate_count,
        now=now,
        enforce=settings.enforce_plan_quotas,
    )
    try:
        outcomes = await event_service.create_events_batch(
            session,
            org_id=context.org_id,
            items=parsed_items,
            max_queued_deliveries=settings.max_queued_deliveries_per_org,
        )
    except Exception:
        await usage_service.release_monthly_event_quota(
            redis, org_id=context.org_id, count=reserved, now=now
        )
        raise

    results: list[BatchItemResult] = []
    created = replayed = failed = deliveries_created_total = 0
    for idx, outcome in enumerate(outcomes):
        if outcome.error is not None:
            failed += 1
            results.append(
                BatchItemResult(
                    index=idx,
                    status_code=outcome.error.status_code,
                    outcome="error",
                    error=BatchItemError(
                        code=outcome.error.code,
                        message=outcome.error.message,
                        details=outcome.error.details,
                    ),
                )
            )
            continue

        assert outcome.result is not None  # noqa: S101
        res = outcome.result
        accepted = EventAccepted(
            id=res.event.id,
            type=res.event.type,
            created_at=res.event.created_at,
            deliveries=res.deliveries_created,
        )
        if res.replayed:
            replayed += 1
            results.append(
                BatchItemResult(index=idx, status_code=200, outcome="replayed", event=accepted)
            )
        else:
            created += 1
            deliveries_created_total += res.deliveries_created
            results.append(
                BatchItemResult(index=idx, status_code=201, outcome="created", event=accepted)
            )

    if reserved > created:
        await usage_service.release_monthly_event_quota(
            redis, org_id=context.org_id, count=reserved - created, now=now
        )
    if created > 0:
        buffered = await usage_service.record_usage(
            redis,
            session,
            org_id=context.org_id,
            at=now,
            events_ingested=created,
            deliveries_created=deliveries_created_total,
        )
        if not buffered:
            await session.commit()

    return BatchEventsResponse(created=created, replayed=replayed, failed=failed, results=results)


@router.get("")
async def list_events(
    context: EventsReadActorDep,
    session: SessionDep,
    type: Annotated[EventType | None, Query(description="Only this event type")] = None,
    since: Annotated[
        datetime | None, Query(description="Only events at or after this time")
    ] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> Page[EventOut]:
    query = newest_first(
        event_service.events_query(context.org_id, event_type=type, since=since),
        Event.created_at,
        Event.id,
        cursor=cursor,
        limit=limit,
    )
    rows = list(await session.scalars(query))
    page, has_more = rows[:limit], len(rows) > limit
    return Page[EventOut](
        items=[EventOut.model_validate(event) for event in page],
        next_cursor=encode_cursor(page[-1].created_at, page[-1].id) if has_more else None,
    )


@router.get("/{event_id}")
async def get_event(
    event_id: uuid.UUID, context: EventsReadActorDep, session: SessionDep
) -> EventOut:
    return EventOut.model_validate(await event_service.get_event(session, context.org_id, event_id))
