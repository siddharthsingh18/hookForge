"""Housekeeping that runs beside delivery, in every worker process.

Each tick (every ``maintenance_interval_seconds``):

1. **Retention:** delete finished events older than ``retention_days``.
2. **Demo reset** (only when ``demo_mode`` is on): once a day, wipe all data and
   seed the demo again. Between resets, if the demo account has gone missing,
   seed it back.

Every step is safe with several workers running it at once: retention takes
disjoint rows (SKIP LOCKED), the reset is guarded by a locked row, and seeding
by an advisory lock. A failing step is logged and retried next tick; it never
stops deliveries.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core.config import Settings
from relay.core.crypto import SecretBox
from relay.core.email import EmailSender
from relay.core.logging import get_logger
from relay.domain.enums import PlanTier
from relay.services import api_keys, demo, notifications, retention, usage
from relay.worker.loop import Worker

log = get_logger("relay.maintenance")


def utc_now() -> datetime:
    return datetime.now(UTC)


class MaintenanceWorker(Worker):
    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        box: SecretBox,
        redis: Redis | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        super().__init__(poll_interval=settings.maintenance_interval_seconds)
        self._sessions = sessions
        self._settings = settings
        self._box = box
        self._redis = redis
        self._clock = clock

    async def tick(self) -> bool:
        now = self._clock()
        if self._redis is not None:
            await self._run(
                "api_key_last_used", api_keys.flush_last_used_at(self._sessions, self._redis)
            )
        steps: list[tuple[str, Callable[[], Awaitable[object]]]] = [
            ("retention", lambda: self._retention(now)),
            ("retention_refresh_tokens", lambda: self._retention_refresh_tokens(now)),
            ("retention_invitations", lambda: self._retention_invitations(now)),
            ("retention_audit_logs", lambda: self._retention_audit_logs(now)),
            ("retention_auth_tokens", lambda: self._retention_auth_tokens(now)),
            ("retention_email_outbox", lambda: self._retention_email_outbox(now)),
        ]
        if self._settings.demo_mode:
            steps.append(("demo", lambda: self._demo(now)))

        for step, factory in steps:
            if self.stopping:
                break
            await self._run(step, factory())
        return False  # always wait for the next interval

    async def _run(self, step: str, work: Awaitable[object]) -> None:
        try:
            await work
        except Exception:
            log.exception("maintenance.step_failed", step=step)

    async def _retention(self, now: datetime) -> None:
        await retention.purge_old_events_by_plan(
            self._sessions,
            now=now,
            free_days=self._settings.limits_for_plan(PlanTier.FREE).retention_days,
            pro_days=self._settings.limits_for_plan(PlanTier.PRO).retention_days,
            enterprise_days=self._settings.limits_for_plan(PlanTier.ENTERPRISE).retention_days,
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _retention_refresh_tokens(self, now: datetime) -> None:
        await retention.purge_expired_refresh_tokens(
            self._sessions,
            cutoff=now - timedelta(days=self._settings.refresh_token_retention_days),
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _retention_invitations(self, now: datetime) -> None:
        await retention.purge_old_invitations(
            self._sessions,
            cutoff=now - timedelta(days=self._settings.invitation_retention_days),
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _retention_audit_logs(self, now: datetime) -> None:
        await retention.purge_old_audit_logs_by_plan(
            self._sessions,
            now=now,
            free_days=self._settings.limits_for_plan(PlanTier.FREE).audit_retention_days,
            pro_days=self._settings.limits_for_plan(PlanTier.PRO).audit_retention_days,
            enterprise_days=self._settings.limits_for_plan(
                PlanTier.ENTERPRISE
            ).audit_retention_days,
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _retention_auth_tokens(self, now: datetime) -> None:
        await retention.purge_expired_auth_tokens(
            self._sessions,
            now=now - timedelta(hours=1),
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _retention_email_outbox(self, now: datetime) -> None:
        await retention.purge_old_email_outbox(
            self._sessions,
            cutoff=now - timedelta(days=self._settings.email_outbox_retention_days),
            batch_size=self._settings.retention_batch_size,
            should_stop=lambda: self.stopping,
        )

    async def _demo(self, now: datetime) -> None:
        reset = await demo.reset_demo_if_due(
            self._sessions, settings=self._settings, box=self._box, now=now
        )
        if reset:
            return
        async with self._sessions() as session:
            exists = await demo.demo_account_exists(session, self._settings)
        if not exists:
            await demo.seed_demo(self._sessions, settings=self._settings, box=self._box, now=now)


class EmailOutboxWorker(Worker):
    """Dispatches pending alert and invitation emails asynchronously."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        sender: EmailSender,
        poll_interval: float,
        batch_size: int = 50,
        max_attempts: int = 5,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        super().__init__(poll_interval=poll_interval)
        self._sessions = sessions
        self._sender = sender
        self._batch_size = batch_size
        self._max_attempts = max_attempts
        self._clock = clock

    async def tick(self) -> bool:
        try:
            sent, _failed = await notifications.flush_email_outbox(
                self._sessions,
                self._sender,
                batch_size=self._batch_size,
                max_attempts=self._max_attempts,
                clock=self._clock,
            )
            return sent >= self._batch_size and not self.stopping
        except Exception:
            log.exception("email_outbox.flush_failed")
            return False


class ApiKeyUsageFlusher(Worker):
    """Flushes debounced API key ``last_used_at`` timestamps from Redis to Postgres."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        poll_interval: float,
    ) -> None:
        super().__init__(poll_interval=poll_interval)
        self._sessions = sessions
        self._redis = redis

    async def tick(self) -> bool:
        try:
            await api_keys.flush_last_used_at(self._sessions, self._redis)
        except Exception:
            log.exception("api_keys.last_used_flush_failed")
        return False


class UsageFlusher(Worker):
    """Flushes buffered daily usage counters from Redis into ``usage_daily``."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        poll_interval: float,
    ) -> None:
        super().__init__(poll_interval=poll_interval)
        self._sessions = sessions
        self._redis = redis

    async def tick(self) -> bool:
        try:
            await usage.flush_usage(self._sessions, self._redis)
        except Exception:
            log.exception("usage.flush_failed")
        return False
