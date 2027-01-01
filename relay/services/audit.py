"""Audit trail: who did what, to which object."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from relay.db.models import AuditLog

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True, slots=True)
class AuditFilter:
    action: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    actor_user_id: uuid.UUID | None = None
    at_from: datetime | None = None
    at_to: datetime | None = None


def record(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: uuid.UUID | str,
    details: dict[str, Any] | None = None,
) -> None:
    """Add an audit entry to the current transaction, so it commits (or rolls
    back) together with the change it describes."""
    session.add(
        AuditLog(
            org_id=org_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            details=details or {},
        )
    )


def audit_logs_query(org_id: uuid.UUID, filters: AuditFilter) -> Select[AuditLog]:
    """Build a strictly tenant-scoped query over ``audit_log``."""
    conditions: list[Any] = [AuditLog.org_id == org_id]
    if filters.action is not None:
        conditions.append(AuditLog.action == filters.action)
    if filters.target_type is not None:
        conditions.append(AuditLog.target_type == filters.target_type)
    if filters.target_id is not None:
        conditions.append(AuditLog.target_id == filters.target_id)
    if filters.actor_user_id is not None:
        conditions.append(AuditLog.actor_user_id == filters.actor_user_id)
    if filters.at_from is not None:
        conditions.append(AuditLog.at >= filters.at_from)
    if filters.at_to is not None:
        conditions.append(AuditLog.at < filters.at_to)
    return select(AuditLog).where(*conditions)


def escape_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula injection when exporting CSV."""
    if value and value[0] in _FORMULA_PREFIXES:
        return "'" + value
    return value
