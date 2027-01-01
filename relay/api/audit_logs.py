"""Tenant-scoped, cursor-paginated, exportable audit log routes."""

import csv
import io
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.api.deps import OrgDep, SessionDep
from relay.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, Page, encode_cursor, newest_first
from relay.db.models import AuditLog
from relay.services import audit as audit_service
from relay.services.audit import AuditFilter

router = APIRouter(prefix="/audit-logs", tags=["audit logs"])

_EXPORT_CHUNK_SIZE = 500


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    org_id: uuid.UUID
    actor_user_id: uuid.UUID | None
    action: str
    target_type: str
    target_id: str
    at: datetime
    details: dict[str, Any]


def _csv_row(entry: AuditLog) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            str(entry.id),
            str(entry.org_id),
            str(entry.actor_user_id) if entry.actor_user_id else "",
            audit_service.escape_csv_cell(entry.action),
            audit_service.escape_csv_cell(entry.target_type),
            audit_service.escape_csv_cell(entry.target_id),
            entry.at.isoformat(),
            audit_service.escape_csv_cell(json.dumps(entry.details, separators=(",", ":"))),
        ]
    )
    return buf.getvalue()


async def _export_stream(
    sessions: async_sessionmaker[AsyncSession],
    *,
    org_id: uuid.UUID,
    filters: AuditFilter,
    cursor: str | None,
    max_rows: int,
    fmt: Literal["csv", "ndjson"],
) -> AsyncIterator[str]:
    if fmt == "csv":
        yield "id,org_id,actor_user_id,action,target_type,target_id,at,details\r\n"

    sent = 0
    next_cursor = cursor
    base_query = audit_service.audit_logs_query(org_id, filters)
    while sent < max_rows:
        chunk_limit = min(_EXPORT_CHUNK_SIZE, max_rows - sent)
        async with sessions() as session:
            rows = list(
                await session.scalars(
                    newest_first(
                        base_query,
                        AuditLog.at,
                        AuditLog.id,
                        cursor=next_cursor,
                        limit=chunk_limit,
                    )
                )
            )
        page, has_more = rows[:chunk_limit], len(rows) > chunk_limit
        if not page:
            break
        for entry in page:
            sent += 1
            if fmt == "csv":
                yield _csv_row(entry)
            else:
                yield AuditLogOut.model_validate(entry).model_dump_json() + "\n"
        if not has_more:
            break
        next_cursor = encode_cursor(page[-1].at, page[-1].id)


@router.get("", response_model=None)
async def list_audit_logs(
    request: Request,
    context: OrgDep,
    session: SessionDep,
    action: Annotated[str | None, Query(max_length=100)] = None,
    target_type: Annotated[str | None, Query(max_length=50)] = None,
    target_id: Annotated[str | None, Query(max_length=100)] = None,
    actor_user_id: uuid.UUID | None = None,
    at_from: Annotated[datetime | None, Query(alias="from")] = None,
    at_to: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    fmt: Annotated[Literal["json", "csv", "ndjson"], Query(alias="format")] = "json",
    export_limit: Annotated[int, Query(ge=1, le=10_000)] = 5000,
) -> Page[AuditLogOut] | Response:
    """List or export tenant audit logs, newest first."""
    filters = AuditFilter(
        action=action,
        target_type=target_type,
        target_id=target_id,
        actor_user_id=actor_user_id,
        at_from=at_from,
        at_to=at_to,
    )
    if fmt == "json":
        rows = list(
            await session.scalars(
                newest_first(
                    audit_service.audit_logs_query(context.org_id, filters),
                    AuditLog.at,
                    AuditLog.id,
                    cursor=cursor,
                    limit=limit,
                )
            )
        )
        page, has_more = rows[:limit], len(rows) > limit
        return Page[AuditLogOut](
            items=[AuditLogOut.model_validate(row) for row in page],
            next_cursor=encode_cursor(page[-1].at, page[-1].id) if has_more else None,
        )

    sessions = cast(async_sessionmaker[AsyncSession], request.app.state.session_factory)
    # Close the request session before streaming so long exports never hold two sessions.
    await session.close()
    media_type = "text/csv; charset=utf-8" if fmt == "csv" else "application/x-ndjson"
    ext = "csv" if fmt == "csv" else "ndjson"
    return StreamingResponse(
        _export_stream(
            sessions,
            org_id=context.org_id,
            filters=filters,
            cursor=cursor,
            max_rows=export_limit,
            fmt=fmt,
        ),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="audit-logs.{ext}"'},
    )
