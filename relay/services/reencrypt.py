"""Resumable batch re-encryption of secrets at rest: ``python -m relay.services.reencrypt``.

Processes rows in small keyset-paginated transactions (``ORDER BY id``) so live
traffic is never blocked behind long locks. When ``RELAY_ENCRYPTION_PRIMARY_KEY_ID``
is set, rows already carrying the target ``v2:<key_id>:`` prefix are skipped in SQL,
making interrupted runs both idempotent and automatically resumable on re-run as well
as via ``--after-id``.
"""

import argparse
import asyncio
import json
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from relay.core.config import Settings, get_settings
from relay.core.crypto import SecretBox
from relay.core.logging import configure_logging, get_logger
from relay.db.models import EndpointSecret, User
from relay.db.session import create_engine, create_session_factory

log = get_logger("relay.reencrypt")


@dataclass(frozen=True, slots=True)
class ReencryptReport:
    target_prefix: str
    scanned: int
    reencrypted: int
    already_current: int
    last_id: str | None
    batches: int
    dry_run: bool


async def reencrypt_endpoint_secrets(
    sessions: async_sessionmaker[AsyncSession],
    box: SecretBox,
    *,
    batch_size: int = 500,
    after_id: uuid.UUID | None = None,
    max_batches: int | None = None,
    dry_run: bool = False,
) -> ReencryptReport:
    """Re-encrypt stale ``EndpointSecret`` rows in keyset-paginated batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    target_prefix = box.primary_prefix
    filter_by_prefix = box.primary_key_id is not None
    cursor = after_id
    scanned = 0
    reencrypted = 0
    already_current = 0
    batches = 0

    while max_batches is None or batches < max_batches:
        async with sessions() as session:
            query = select(EndpointSecret).order_by(EndpointSecret.id.asc()).limit(batch_size)
            if cursor is not None:
                query = query.where(EndpointSecret.id > cursor)
            if filter_by_prefix:
                query = query.where(~EndpointSecret.secret_encrypted.startswith(target_prefix))
            if not dry_run:
                query = query.with_for_update(skip_locked=True)

            rows = list(await session.scalars(query))
            if not rows:
                break

            batches += 1
            for row in rows:
                scanned += 1
                updated, changed = box.reencrypt(row.secret_encrypted, context=str(row.endpoint_id))
                if changed:
                    reencrypted += 1
                    if not dry_run:
                        row.secret_encrypted = updated
                else:
                    already_current += 1
            cursor = rows[-1].id

            if not dry_run:
                await session.commit()
            else:
                await session.rollback()

            log.info(
                "reencrypt.batch",
                table="endpoint_secrets",
                batch=batches,
                scanned=len(rows),
                reencrypted=reencrypted,
                last_id=str(cursor),
                dry_run=dry_run,
            )

    return ReencryptReport(
        target_prefix=target_prefix,
        scanned=scanned,
        reencrypted=reencrypted,
        already_current=already_current,
        last_id=str(cursor) if cursor is not None else None,
        batches=batches,
        dry_run=dry_run,
    )


async def reencrypt_mfa_secrets(
    sessions: async_sessionmaker[AsyncSession],
    box: SecretBox,
    *,
    batch_size: int = 500,
    after_id: uuid.UUID | None = None,
    max_batches: int | None = None,
    dry_run: bool = False,
) -> ReencryptReport:
    """Re-encrypt stale ``User.mfa_secret_encrypted`` rows in keyset-paginated batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    target_prefix = box.primary_prefix
    filter_by_prefix = box.primary_key_id is not None
    cursor = after_id
    scanned = 0
    reencrypted = 0
    already_current = 0
    batches = 0

    while max_batches is None or batches < max_batches:
        async with sessions() as session:
            query = (
                select(User)
                .where(User.mfa_secret_encrypted.is_not(None))
                .order_by(User.id.asc())
                .limit(batch_size)
            )
            if cursor is not None:
                query = query.where(User.id > cursor)
            if filter_by_prefix:
                query = query.where(~User.mfa_secret_encrypted.startswith(target_prefix))
            if not dry_run:
                query = query.with_for_update(skip_locked=True)

            rows = list(await session.scalars(query))
            if not rows:
                break

            batches += 1
            for user in rows:
                assert user.mfa_secret_encrypted is not None  # noqa: S101
                scanned += 1
                updated, changed = box.reencrypt(
                    user.mfa_secret_encrypted, context=f"mfa:{user.id}"
                )
                if changed:
                    reencrypted += 1
                    if not dry_run:
                        user.mfa_secret_encrypted = updated
                else:
                    already_current += 1
            cursor = rows[-1].id

            if not dry_run:
                await session.commit()
            else:
                await session.rollback()

    return ReencryptReport(
        target_prefix=target_prefix,
        scanned=scanned,
        reencrypted=reencrypted,
        already_current=already_current,
        last_id=str(cursor) if cursor is not None else None,
        batches=batches,
        dry_run=dry_run,
    )


async def _run(
    settings: Settings,
    *,
    target: str,
    batch_size: int,
    after_id: uuid.UUID | None,
    max_batches: int | None,
    dry_run: bool,
) -> dict[str, ReencryptReport]:
    engine: AsyncEngine = create_engine(settings, application_name="relay-reencrypt")
    try:
        sessions = create_session_factory(engine)
        box = settings.build_secret_box()
        results: dict[str, ReencryptReport] = {}
        if target in {"endpoint_secrets", "all"}:
            results["endpoint_secrets"] = await reencrypt_endpoint_secrets(
                sessions,
                box,
                batch_size=batch_size,
                after_id=after_id if target == "endpoint_secrets" else None,
                max_batches=max_batches,
                dry_run=dry_run,
            )
        if target in {"mfa_secrets", "all"}:
            results["mfa_secrets"] = await reencrypt_mfa_secrets(
                sessions,
                box,
                batch_size=batch_size,
                after_id=after_id if target == "mfa_secrets" else None,
                max_batches=max_batches,
                dry_run=dry_run,
            )
        return results
    finally:
        await engine.dispose()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Re-encrypt stored secrets to the primary key.")
    parser.add_argument(
        "--target", choices=("all", "endpoint_secrets", "mfa_secrets"), default="all"
    )
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--after-id", type=uuid.UUID, default=None)
    parser.add_argument("--max-batches", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    reports = asyncio.run(
        _run(
            settings,
            target=args.target,
            batch_size=args.batch_size,
            after_id=args.after_id,
            max_batches=args.max_batches,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps({name: asdict(report) for name, report in reports.items()}))


if __name__ == "__main__":
    main()
