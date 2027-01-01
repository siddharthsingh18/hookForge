"""Single-source Prometheus collector for PostgreSQL queue gauges."""

from collections.abc import Iterable
from dataclasses import dataclass

from prometheus_client.metrics_core import GaugeMetricFamily, Metric
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from relay.core.metrics import QUEUE_STATUSES

_QUEUE_DEPTH = text(
    """
    SELECT status, count(*) AS deliveries
    FROM deliveries
    WHERE status IN ('pending', 'retrying', 'in_flight')
    GROUP BY status
    """
)

# "Overdue" only counts deliveries a worker could take right now: due, and for an
# active non-deleted endpoint. Deliveries waiting on paused/disabled endpoints or
# future retry/deliver_at timestamps are excluded.
_OLDEST_DUE = text(
    """
    SELECT coalesce(extract(epoch FROM now() - min(d.next_attempt_at)), 0)
    FROM deliveries d
    JOIN endpoints e ON e.id = d.endpoint_id
    WHERE d.status IN ('pending', 'retrying')
      AND d.next_attempt_at <= now()
      AND e.status = 'active'
      AND e.deleted_at IS NULL
    """
)

_OPEN_BREAKERS = text(
    """
    SELECT count(*)
    FROM endpoints
    WHERE deleted_at IS NULL
      AND breaker_state <> 'closed'
    """
)


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    depth: dict[str, int]
    oldest_pending_age_seconds: float
    breaker_open_endpoints: int


async def fetch_queue_snapshot(engine: AsyncEngine) -> QueueSnapshot:
    """Query the current queue depth, lag, and open breaker count in one connection."""
    async with engine.connect() as connection:
        depth = {row.status: int(row.deliveries) for row in await connection.execute(_QUEUE_DEPTH)}
        oldest = await connection.scalar(_OLDEST_DUE)
        breakers = await connection.scalar(_OPEN_BREAKERS)
    return QueueSnapshot(
        depth={status: depth.get(status, 0) for status in QUEUE_STATUSES},
        oldest_pending_age_seconds=max(float(oldest or 0.0), 0.0),
        breaker_open_endpoints=int(breakers or 0),
    )


def build_queue_metric_families(snapshot: QueueSnapshot) -> list[GaugeMetricFamily]:
    """Convert a ``QueueSnapshot`` into Prometheus metric families."""
    depth = GaugeMetricFamily(
        "relay_queue_depth",
        "Deliveries that are not finished yet, by status.",
        labels=["status"],
    )
    for status in QUEUE_STATUSES:
        depth.add_metric([status], float(snapshot.depth.get(status, 0)))

    oldest = GaugeMetricFamily(
        "relay_oldest_pending_age_seconds",
        "How overdue the most overdue deliverable delivery is. Near zero when workers keep up.",
    )
    oldest.add_metric([], snapshot.oldest_pending_age_seconds)

    breakers = GaugeMetricFamily(
        "relay_breaker_open_endpoints",
        "Endpoints whose circuit breaker is open or half-open (deliveries on hold).",
    )
    breakers.add_metric([], float(snapshot.breaker_open_endpoints))

    return [depth, oldest, breakers]


class QueueSnapshotCollector:
    """Prometheus custom Collector emitting the cluster-wide queue gauges."""

    def __init__(self, snapshot: QueueSnapshot | None = None) -> None:
        self._snapshot = snapshot

    def set_snapshot(self, snapshot: QueueSnapshot) -> None:
        self._snapshot = snapshot

    def collect(self) -> Iterable[Metric]:
        if self._snapshot is None:
            return []
        return build_queue_metric_families(self._snapshot)
