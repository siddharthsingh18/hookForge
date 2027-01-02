"""Online-safe PostgreSQL migration helpers."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy import Connection

_INVALID_INDEX_SQL = sa.text(
    """
    SELECT 1
    FROM pg_class c
    JOIN pg_index i ON i.indexrelid = c.oid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = current_schema()
      AND c.relname = :name
      AND NOT i.indisvalid
    """
)


def _is_offline_sql() -> bool:
    try:
        return bool(op.get_context().as_sql)
    except AttributeError:
        return False


@contextmanager
def autocommit_lock_timeout(conn: Connection, *, ms: int = 2000) -> Iterator[None]:
    """Bound DDL lock wait times during autocommit blocks."""
    if _is_offline_sql():
        yield
        return
    conn.execute(sa.text("SELECT set_config('lock_timeout', :val, false)"), {"val": f"{int(ms)}ms"})
    try:
        yield
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', '0', false)"))


def set_local_lock_timeout(conn: Connection, *, ms: int = 2000) -> None:
    """Bound lock wait time for the current transaction."""
    if not _is_offline_sql():
        conn.execute(
            sa.text("SELECT set_config('lock_timeout', :val, true)"), {"val": f"{int(ms)}ms"}
        )


def drop_invalid_index(conn: Connection, index_name: str) -> None:
    """Drop an INVALID index left behind by an interrupted CONCURRENTLY build."""
    if _is_offline_sql():
        return
    if conn.execute(_INVALID_INDEX_SQL, {"name": index_name}).first() is not None:
        conn.execute(sa.text(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"'))


def create_index_concurrently(
    index_name: str,
    table_name: str,
    columns: Sequence[str | sa.ColumnElement[Any]],
    *,
    unique: bool = False,
    postgresql_where: sa.TextClause | None = None,
) -> None:
    """Clean up any failed INVALID attempt, then build the index CONCURRENTLY."""
    drop_invalid_index(op.get_bind(), index_name)
    op.create_index(
        index_name,
        table_name,
        columns,
        unique=unique,
        if_not_exists=True,
        postgresql_concurrently=True,
        postgresql_where=postgresql_where,
    )


def drop_index_concurrently(
    index_name: str,
    table_name: str,
    *,
    postgresql_where: sa.TextClause | None = None,
) -> None:
    """Drop an index CONCURRENTLY if present."""
    op.drop_index(
        index_name,
        table_name=table_name,
        if_exists=True,
        postgresql_concurrently=True,
        postgresql_where=postgresql_where,
    )


def run_batched(conn: Connection, statement: sa.TextClause, *, batch_size: int = 5000) -> int:
    """Execute a batched SQL statement repeatedly inside autocommit until 0 rows match."""
    total = 0
    while True:
        result = conn.execute(statement, {"batch_size": batch_size})
        if result.rowcount == 0:
            break
        total += result.rowcount
    return total


def attach_unique_using_index(
    conn: Connection, table_name: str, constraint_name: str, index_name: str
) -> None:
    """Attach a UNIQUE constraint to a prebuilt unique index."""
    if not _is_offline_sql():
        exists = conn.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint c "
                "JOIN pg_namespace n ON n.oid = c.connamespace "
                "WHERE n.nspname = current_schema() AND c.conname = :name"
            ),
            {"name": constraint_name},
        ).first()
        if exists is not None:
            return
    set_local_lock_timeout(conn)
    op.execute(
        f'ALTER TABLE "{table_name}" ADD CONSTRAINT "{constraint_name}" '
        f'UNIQUE USING INDEX "{index_name}"'
    )


def add_and_validate_constraint(
    conn: Connection, table_name: str, constraint_name: str, definition: str
) -> None:
    """Add a CHECK or FOREIGN KEY as NOT VALID under lock_timeout, then VALIDATE."""
    set_local_lock_timeout(conn)
    op.execute(
        f'ALTER TABLE "{table_name}" ADD CONSTRAINT "{constraint_name}" {definition} NOT VALID'
    )
    op.execute(f'ALTER TABLE "{table_name}" VALIDATE CONSTRAINT "{constraint_name}"')


def drop_constraint_if_exists(conn: Connection, table_name: str, constraint_name: str) -> None:
    """Drop a named constraint without Alembic naming-convention double-prefixing."""
    set_local_lock_timeout(conn)
    op.execute(f'ALTER TABLE "{table_name}" DROP CONSTRAINT IF EXISTS "{constraint_name}"')
