# 0009. Read Replica Routing and Failover Policy

- **Status:** proposed (not implemented; design proposal only)
- **Date:** 2027-01-01

## Context

Read-heavy dashboard analytics (`GET /v1/stats/overview`, `GET /v1/endpoints/health`), paginated explorer views (`GET /v1/deliveries`, `GET /v1/audit-logs`), usage reporting (`GET /v1/orgs/usage`), and Prometheus snapshot scraping (`relay.collector`) currently execute against the primary PostgreSQL database. Under high read/export concurrency or expensive `24h` `attempts` percentile aggregations, analytical queries compete for primary CPU, buffer cache, and connection slots with ingest writes and worker claims.

Because PostgreSQL physical streaming replicas are asynchronous (`wal_receiver` lag typically milliseconds to seconds), routing correctness-critical queries to a replica would introduce authentication bypasses, stale quotas, lost idempotency guarantees, and UI read-after-write regressions.

## Query Classification

### Safe for Read Replica (bounded lag tolerant)

- **`relay/services/stats.py` (`overview` / `endpoint_health`):** 24-hour bucketed `attempts` aggregations (`percentile_cont`), totals, and per-endpoint health rollups. Seconds of replication lag do not compromise correctness.
- **`relay/services/deliveries.py` (`list_deliveries` / `get_delivery`) & `events.py` (`list_events`):** Historical browsing, cursor pagination, and payload/attempt inspection **except** immediately after a user mutation on the same session (see Read-After-Write pinning below).
- **`relay/services/audit.py` (`audit_logs_query` / CSV & NDJSON export):** Paginated compliance reads and large streaming exports (`GET /v1/audit-logs`, `/export`), offloading heavy sequential/index scans cleanly from the primary.
- **`relay/services/usage.py` (historical `UsageDaily` summary reads):** Multi-day usage charts over `usage_daily` (`GET /v1/orgs/usage`).
- **`relay/collector.py` (`fetch_queue_snapshot`):** Cluster-wide queue depth/lag gauges (`relay_queue_depth`, `relay_oldest_pending_age_seconds`, `relay_breaker_open_endpoints`) when replica lag is healthy (`<= max_lag_seconds`), keeping alert-sensitive age math within bounded lag.

### Must Stay on Primary (strict consistency & security)

- **Authentication, revocation & RBAC (`auth.py`, `api_keys.py`, `orgs` / `memberships`):** Login, refresh-token rotation/reuse checks, `revoked_access_tokens` fallback checks, password reset, email verification, TOTP MFA verification, API-key PostgreSQL fallback/creation/revocation, and org role/membership enforcement. A lagged replica could otherwise accept a newly revoked key or password reset link twice.
- **Event ingestion & quotas (`events.py`, `usage.py`):** `Idempotency-Key` uniqueness checks, `_COUNT_QUEUED_CAPPED`, monthly quota reservation reconciliation (`Organization.plan`, `UsageDaily`), and transactional outbox writes.
- **Worker pipeline & outbox (`claim.py`, `deliver.py`, `maintenance.py`):** `FOR UPDATE SKIP LOCKED` claims, lease renewals, `sweep_expired`, endpoint secret loads, circuit-breaker state transitions, `EmailOutbox` claims, and retention deletes.
- **All write transactions and post-mutation confirmations:** Creating/updating/deleting endpoints, rotating secrets, pause/resume/re-enable, and delivery replay.

## Routing, Read-After-Write Sticky Primary & Fallback

1. **Configuration & Session Split:** Introduce optional `RELAY_READ_REPLICA_URL` and `RELAY_REPLICA_MAX_LAG_SECONDS` (default `5.0`), creating a second `AsyncEngine` (`application_name="relay-api-read"`) and FastAPI `ReadSessionDep` alongside primary `SessionDep`. When `RELAY_READ_REPLICA_URL` is unset, `ReadSessionDep` aliases the primary engine cleanly.
2. **Read-After-Write Session Pinning:** After any state-changing dashboard mutation (`POST`, `PATCH`, `DELETE` by a user session), set a short-lived Redis key `raw_pin:{org_id}:{user_id}` (TTL `max(5s, ceil(replica_lag) + 2s)`). While set, `ReadSessionDep` routes that user's GET explorer/endpoint/delivery requests to the primary so immediate page reloads reflect their change.
3. **Lag Check & Circuit-Breaker Fallback to Primary:**
   - Background health check (every 5s in API/collector, or cached in Redis/process state) runs `SELECT EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp())) AS lag_seconds, pg_is_in_recovery()`.
   - If the replica connection fails (`SQLAlchemyError`/`TimeoutError`), `pg_is_in_recovery()` is false, or `lag_seconds > RELAY_REPLICA_MAX_LAG_SECONDS`, flip a local hysteresis breaker for e.g. `15s` and route `ReadSessionDep` seamlessly to the **primary** with metric `relay_read_replica_fallback_total{reason=...}`.
   - Read replica queries must never raise user-visible `500` errors on replica restart/lag; fallback happens before query execution (or once cleanly on read-only transient `OperationalError`).

## Consequences

- **Positive:** Isolates expensive audit exports and 24-hour analytics scans from write/claim IOPS while protecting security tokens, idempotency, and worker leases on the primary.
- **Trade-offs / When to implement:** Adds replica lag monitoring, connection pool tuning, and failover testing obligations. Justified only once read analytics or audit exports push primary CPU/buffer contention noticeably.
