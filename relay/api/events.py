"""Event ingestion (API key) and browsing (dashboard)."""

import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from relay.api.deps import (
    EventsReadActorDep,
    EventsWriteKeyDep,
    RedisDep,
    SessionDep,
    SettingsDep,
)
from relay.api.endpoints import EventType
from relay.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Page, encode_cursor, newest_first
from relay.core.errors import AppError
from relay.db.models import Event
from relay.services import events as event_service
from relay.services.events import BatchEventInput

router = APIRouter(prefix="/events", tags=["events"])

IdempotencyKey = Annotated[
    str, StringConstraints(min_length=1, max_length=255, pattern=r"^[\x21-\x7e]+$")
]
_MAX_BATCH_BODY_BYTES = 10 * 1024 * 1024


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EventType = Field(examples=["order.paid"])
    payload: dict[str, Any] = Field(examples=[{"order_id": 42, "amount": 1999}])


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
    idempotency_key: str | None
    created_at: datetime


class BatchEventItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: EventType
    payload: dict[str, Any]
    idempotency_key: IdempotencyKey | None = None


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


def _reject(message: str, error_type: str) -> AppError:
    details = [{"loc": ["body", "payload"], "msg": message, "type": error_type}]
    return AppError(422, "validation_error", "The request is not valid.", details)


def _check_storable(payload: dict[str, Any]) -> None:
    """Refuse payloads that are valid for Python but not for JSON or PostgreSQL.

    Without this they fail deep inside the database driver and surface as a 500.
    """
    try:
        # allow_nan=False: Infinity and NaN (e.g. from 1e999) are not JSON.
        encoded = json.dumps(payload, allow_nan=False)
    except ValueError as exc:
        raise _reject(
            "The payload contains a number that is not valid JSON (Infinity or NaN).",
            "payload_not_finite",
        ) from exc
    if "\\u0000" in encoded:
        # PostgreSQL's jsonb cannot store the NUL character.
        raise _reject("The payload must not contain NUL characters.", "payload_nul_character")


def _validation_error(
    exc: ValidationError, *, prefix: tuple[str | int, ...] = ("body",)
) -> AppError:
    details = [
        {"loc": [*prefix, *error["loc"]], "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_input=False, include_url=False, include_context=False)
    ]
    return AppError(422, "validation_error", "The request is not valid.", details)


def _parse_event(body: bytes) -> EventIn:
    try:
        event = EventIn.model_validate_json(body)
        _check_storable(event.payload)
        return event
    except ValidationError as exc:
        raise _validation_error(exc) from exc


def _parse_batch_item(raw: Any, index: int) -> BatchEventInput | AppError:
    try:
        item = BatchEventItem.model_validate(raw)
        _check_storable(item.payload)
        return BatchEventInput(
            event_type=item.type, payload=item.payload, idempotency_key=item.idempotency_key
        )
    except AppError as exc:
        return exc
    except ValidationError as exc:
        return _validation_error(exc, prefix=("body", "items", index))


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
    event_in = _parse_event(await _read_body(request, settings.max_event_bytes))
    await event_service.enforce_ingest_rate_limits(
        redis,
        org_id=context.org_id,
        api_key_id=context.api_key_id,
        settings=settings,
        key_rate_limit_per_sec=context.rate_limit_per_sec,
    )
    result = await event_service.create_event(
        session,
        org_id=context.org_id,
        event_type=event_in.type,
        payload=event_in.payload,
        idempotency_key=idempotency_key,
        max_queued_deliveries=settings.max_queued_deliveries_per_org,
    )
    if result.replayed:
        response.status_code = 200
        response.headers["Idempotent-Replayed"] = "true"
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

    parsed_items = [_parse_batch_item(raw, idx) for idx, raw in enumerate(envelope.items)]
    outcomes = await event_service.create_events_batch(
        session,
        org_id=context.org_id,
        items=parsed_items,
        max_queued_deliveries=settings.max_queued_deliveries_per_org,
    )

    results: list[BatchItemResult] = []
    created = replayed = failed = 0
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
            results.append(
                BatchItemResult(index=idx, status_code=201, outcome="created", event=accepted)
            )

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
