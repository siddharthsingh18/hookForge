"""Run database migrations: ``python -m relay.db.migrate [upgrade|downgrade|current] [revision]``.

The migration scripts ship inside the ``relay`` package, so this works in the
production image, where there is no ``alembic.ini``. Write actions acquire a
session-level PostgreSQL advisory lock so concurrent pre-deploy tasks serialize
cleanly, even across migrations that use ``autocommit_block()``.
"""

import argparse
import asyncio
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from relay.core.config import get_settings
from relay.core.logging import configure_logging, get_logger

log = get_logger("relay.migrate")

# Deterministic signed 64-bit key ("RELAY\x00\x00\x01") for Postgres advisory locks.
MIGRATION_LOCK_KEY = 0x5245_4C41_5900_0001
MigrationAction = Literal["upgrade", "downgrade", "current"]


def alembic_config(database_url: str | None = None) -> Config:
    config = Config()
    # "package:folder" form: resolved from the installed package, not the working directory.
    config.set_main_option("script_location", "relay.db:migrations")
    if database_url is not None:
        # Alembic's config uses %-interpolation, so a literal % must be doubled.
        config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return config


@contextmanager
def migration_advisory_lock(
    database_url: str,
    *,
    lock_key: int = MIGRATION_LOCK_KEY,
    timeout_seconds: float = 300.0,
    poll_interval_seconds: float = 0.1,
) -> Iterator[None]:
    """Hold a PostgreSQL session advisory lock for the lifetime of the ``with`` block."""
    ready = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    async def _hold_lock() -> None:
        engine = create_async_engine(
            database_url,
            poolclass=NullPool,
            isolation_level="AUTOCOMMIT",
            connect_args={
                "timeout": 5,
                "server_settings": {"application_name": "relay-migrate-lock"},
            },
        )
        acquired = False
        try:
            async with engine.connect() as conn:
                deadline = time.monotonic() + timeout_seconds
                logged_wait = False
                while True:
                    acquired = bool(
                        await conn.scalar(
                            text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}
                        )
                    )
                    if acquired:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {timeout_seconds:.1f}s waiting for "
                            "migration advisory lock."
                        )
                    if not logged_wait:
                        log.info("migrate.waiting_for_lock", lock_key=lock_key)
                        logged_wait = True
                    await asyncio.sleep(poll_interval_seconds)

                log.info("migrate.lock_acquired", lock_key=lock_key)
                ready.set()
                try:
                    await asyncio.to_thread(release.wait)
                finally:
                    await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                    log.info("migrate.lock_released", lock_key=lock_key)
        except BaseException as exc:
            errors.append(exc)
            ready.set()
        finally:
            await engine.dispose()

    thread = threading.Thread(
        target=lambda: asyncio.run(_hold_lock()),
        name="relay-migrate-lock",
        daemon=True,
    )
    thread.start()
    ready.wait()
    if errors:
        release.set()
        thread.join(timeout=5)
        raise errors[0]

    try:
        yield
    finally:
        release.set()
        thread.join(timeout=10)

    if errors:
        raise errors[0]


def run_migrations(
    action: MigrationAction = "upgrade",
    revision: str | None = None,
    *,
    database_url: str | None = None,
    lock_timeout_seconds: float | None = None,
) -> None:
    """Execute a migration action, guarding schema changes with the advisory lock."""
    settings = get_settings()
    url = database_url or settings.database_url
    timeout = (
        lock_timeout_seconds
        if lock_timeout_seconds is not None
        else settings.migration_lock_timeout_seconds
    )
    config = alembic_config(database_url)

    if action == "current":
        command.current(config, verbose=True)
        return

    with migration_advisory_lock(url, timeout_seconds=timeout):
        if action == "upgrade":
            target = revision or "head"
            command.upgrade(config, target)
            log.info("migrate.upgraded", revision=target)
        else:
            if revision is None:
                raise ValueError("downgrade needs a target revision, e.g. 'downgrade -1'")
            command.downgrade(config, revision)
            log.info("migrate.downgraded", revision=revision)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m relay.db.migrate")
    parser.add_argument(
        "action", nargs="?", default="upgrade", choices=["upgrade", "downgrade", "current"]
    )
    parser.add_argument("revision", nargs="?", default=None)
    parser.add_argument("--lock-timeout", type=float, default=None)
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    try:
        run_migrations(
            args.action,
            args.revision,
            lock_timeout_seconds=args.lock_timeout,
        )
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
