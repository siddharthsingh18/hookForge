"""The worker's main loop and lifecycle.

``DeliveryWorker`` maintains a bounded pool of at most ``concurrency`` in-flight
tasks and refills freed slots immediately without waiting for slow deliveries
in the same batch. It never claims more deliveries than can start promptly,
renews leases for long-running in-flight tasks, coordinates lease sweeps across
workers, and drains active tasks cleanly on SIGTERM/SIGINT.
"""

import asyncio
import contextlib
import os
import signal
import socket
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from relay.core import metrics
from relay.core.logging import get_logger
from relay.worker.claim import claim_due, renew_leases, sweep_expired_if_due

log = get_logger("relay.worker")


def new_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


class Worker:
    def __init__(self, *, poll_interval: float) -> None:
        self.worker_id = new_worker_id()
        self._poll_interval = poll_interval
        self._stop = asyncio.Event()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def request_stop(self) -> None:
        if not self._stop.is_set():
            log.info("worker.stop_requested", worker_id=self.worker_id)
            self._stop.set()

    async def run(self) -> None:
        log.info("worker.started", worker_id=self.worker_id, poll_interval=self._poll_interval)
        try:
            while not self._stop.is_set():
                more_work_waiting = await self.tick()
                if not more_work_waiting:
                    await self._sleep_until_next_tick()
        finally:
            log.info("worker.stopped", worker_id=self.worker_id)

    async def tick(self) -> bool | None:
        """One unit of work. Return True to skip the sleep and tick again at once."""
        return None

    async def _sleep_until_next_tick(self) -> None:
        # Wakes immediately when a stop is requested instead of finishing the sleep.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval)


class DeliveryWorker(Worker):
    """Claims due deliveries and processes them in a bounded refilling pool."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        process: Callable[[uuid.UUID], Awaitable[None]],
        poll_interval: float,
        batch_size: int,
        concurrency: int,
        lock_seconds: float,
        worker_id: str | None = None,
        breaker_cooldown_seconds: int = 60,
        max_probes: int = 5,
        sweep_interval: float = 10.0,
    ) -> None:
        super().__init__(poll_interval=poll_interval)
        if worker_id is not None:
            self.worker_id = worker_id
        self._sessions = sessions
        self._process = process
        self._batch_size = batch_size
        self._concurrency = concurrency
        self._lock_seconds = lock_seconds
        self._breaker_cooldown_seconds = breaker_cooldown_seconds
        self._max_probes = max_probes
        self._sweep_interval = timedelta(seconds=sweep_interval)
        self._slots = asyncio.Semaphore(concurrency)
        self._in_flight: dict[asyncio.Task[None], uuid.UUID] = {}

    async def _sweep(self) -> None:
        recovered = await sweep_expired_if_due(self._sessions, min_interval=self._sweep_interval)
        if recovered:
            metrics.LEASES_RECOVERED.inc(len(recovered))
            log.warning("worker.recovered_expired_leases", count=len(recovered))

    async def _claim(self, limit: int) -> list[uuid.UUID]:
        if limit <= 0:
            return []
        return await claim_due(
            self._sessions,
            worker_id=self.worker_id,
            limit=limit,
            lock_seconds=self._lock_seconds,
            breaker_cooldown_seconds=self._breaker_cooldown_seconds,
            probe_timeout_seconds=self._lock_seconds,
            max_probes=self._max_probes,
        )

    async def tick(self) -> bool:
        """Stepped execution for tests: sweep, claim up to available slots, and finish them."""
        claim_limit = min(self._batch_size, self._concurrency - len(self._in_flight))
        if claim_limit <= 0:
            return False
        try:
            await self._sweep()
            claimed = await self._claim(claim_limit)
        except Exception:
            # The database being briefly unavailable must not kill the worker.
            log.exception("worker.claim_failed")
            return False

        await asyncio.gather(*(self._process_one(delivery_id) for delivery_id in claimed))
        return len(claimed) == claim_limit

    def _reap_task(self, task: asyncio.Task[None]) -> None:
        self._in_flight.pop(task, None)

    async def _renew_loop(self) -> None:
        interval = max(self._lock_seconds / 3.0, 0.05)
        while True:
            await asyncio.sleep(interval)
            active_ids = list(self._in_flight.values())
            if not active_ids:
                continue
            try:
                await renew_leases(
                    self._sessions,
                    delivery_ids=active_ids,
                    worker_id=self.worker_id,
                    lock_seconds=self._lock_seconds,
                )
            except Exception:
                log.exception("worker.lease_renew_failed")

    async def run(self) -> None:
        log.info(
            "worker.started",
            worker_id=self.worker_id,
            poll_interval=self._poll_interval,
            concurrency=self._concurrency,
            batch_size=self._batch_size,
        )
        stop_task = asyncio.create_task(self._stop.wait())
        renew_task = asyncio.create_task(self._renew_loop())
        try:
            while not self._stop.is_set():
                available = self._concurrency - len(self._in_flight)
                claim_limit = min(self._batch_size, available)
                claimed: list[uuid.UUID] = []
                claim_failed = False
                if claim_limit > 0:
                    try:
                        await self._sweep()
                        claimed = await self._claim(claim_limit)
                    except Exception:
                        log.exception("worker.claim_failed")
                        claim_failed = True
                    for delivery_id in claimed:
                        task = asyncio.create_task(self._process_one(delivery_id))
                        self._in_flight[task] = delivery_id
                        task.add_done_callback(self._reap_task)

                if self._stop.is_set():
                    break
                if (
                    not claim_failed
                    and claim_limit > 0
                    and len(claimed) == claim_limit
                    and len(self._in_flight) < self._concurrency
                ):
                    await asyncio.sleep(0)
                    continue
                if self._in_flight:
                    timeout = (
                        None
                        if (not claim_failed and len(self._in_flight) >= self._concurrency)
                        else self._poll_interval
                    )
                    await asyncio.wait(
                        [*self._in_flight.keys(), stop_task],
                        timeout=timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await self._sleep_until_next_tick()
        finally:
            if self._in_flight:
                log.info("worker.draining", worker_id=self.worker_id, count=len(self._in_flight))
                await asyncio.gather(*list(self._in_flight), return_exceptions=True)
            for helper in (renew_task, stop_task):
                helper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await helper
            log.info("worker.stopped", worker_id=self.worker_id)

    async def _process_one(self, delivery_id: uuid.UUID) -> None:
        async with self._slots:
            try:
                await self._process(delivery_id)
            except Exception:
                # One bad delivery must not take the batch down. It stays
                # in_flight; once its lease expires the sweeper re-queues it.
                log.exception("worker.delivery_crashed", delivery_id=str(delivery_id))


def install_signal_handlers(on_stop: Callable[[], None]) -> None:
    """Call ``on_stop`` on SIGTERM (docker stop) and SIGINT (Ctrl+C)."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, on_stop)
        except NotImplementedError:
            # Windows event loops don't support add_signal_handler; fall back to
            # signal.signal and hop back onto the loop thread safely.
            signal.signal(sig, lambda _signum, _frame: loop.call_soon_threadsafe(on_stop))
