# 0008. Production Hardening Architecture (Queue Fairness, Auth, Features & Operations)

- **Status:** accepted
- **Date:** 2027-01-01

## Context

Relay's initial implementation favored simplicity (single process per container, inline DB API-key lookup per request, naive FIFO worker claims, per-delivery attempt counts and row locks, single encryption key, inline queue gauges on `/metrics`). Under multi-tenant production traffic these choices introduced noisy-neighbor starvation, DB contention, operational single points of failure, and security exposure.

## Options considered

1. **Migrate the queue to an external broker (Kafka/SQS/RabbitMQ) and rewrite workers.** Gains higher raw broker fan-out at the cost of breaking Relay's single-transaction PostgreSQL outbox guarantee, losing ACID dead-letter state transitions, and adding operational infrastructure.
2. **Harden the PostgreSQL + Redis + FastAPI architecture incrementally across five targeted phases.** Preserves transactional outbox consistency and existing contracts while adding fair claiming, pooled HTTP transport, Redis auth/health caching, key-ring encryption, multi-tenant email/usage controls, and split scalable operations.

## Decision

Keep the PostgreSQL transactional outbox and harden each subsystem in place:

1. **Fair queue scheduling & lockless healthy delivery (`claim.py`, `deliver.py`, `loop.py`):** Claim skips cooling-down open breakers and throttled endpoints, caps concurrent half-open recovery probes, interleaves eligible endpoints round-robin across organisations and endpoints (`row_number()`), maintains a bounded asyncio refill pool with heartbeat lease renewal, uses a denormalized `total_attempts` counter, and omits row locks on healthy deliveries.
2. **Transport pooling without weakening SSRF (`sender.py`):** Pool connections inside `_PinnedPoolingTransport` keyed strictly by `(scheme, hostname, port, vetted_ip)` with bounded LRU eviction and automatic failover across additional vetted IPs on connection failure.
3. **Ingestion, indexing & retention (`events.py`, `stats.py`, `retention.py`):** Weighted Redis token buckets per org/key, org queued-delivery backpressure, `POST /v1/events/batch` (max 100 items), composite indexes verified with `EXPLAIN (ANALYZE, BUFFERS)`, cached overview/health stats, staggered chunked bulk replay, and cancellable per-plan retention loops. (Time-based partitioning remains a proposed design in ADR 0007.)
4. **Security & tenant controls (`crypto.py`, `totp.py`, `middleware.py`, `api_keys.py`):** Authenticated AES-GCM key ring (`v2:<key_id>:...`) preserving `v1` backwards compatibility + resumable CLI re-encryption; CIDR-restricted forwarded header trust; strict `allowed_origins` CORS; immediate JWT revocation, email verification, password reset, and stdlib RFC 6238 TOTP MFA; API-key expiry, scopes, rate limits, and CIDR allowlists; production guards on `/docs`, `/openapi.json`, and `/metrics`.
5. **Product & multi-tenant lifecycle (`notifications.py`, `audit.py`, `endpoints.py`, `usage.py`):** Transactional `EmailOutbox` with `dedup_key` flood suppression and `BackgroundTasks` dispatch; `410 Gone` and prolonged-failure auto-disable; soft-delete preserving delivery history; safe custom headers, raw payload signing, wildcard `event_types`, and scheduled `deliver_at`; paginated/exportable `GET /v1/audit-logs`; Redis-buffered daily usage metering and plan enforcement.
6. **Split operations (`migrate.py`, `collector.py`, `api/__main__.py`, `render.yaml`, `docker-compose.yml`):** Serialize migrations via a session-level PostgreSQL advisory lock as a pre-deploy step, aggregate worker Prometheus metrics with `PROMETHEUS_MULTIPROC_DIR`, offload cluster-wide queue gauges to a single dedicated collector (`python -m relay.collector`), and deploy API, worker, and collector as independently scalable services.

## Consequences

- **Positive:** Multi-tenant fairness under noisy workloads, lower SQL overhead per ingest/delivery, horizontal scaling of both API processes and worker replicas, zero-downtime advisory-locked migrations, and clean single-source queue observability.
- **Trade-offs / Revisit triggers:** High-cardinality workloads (>10M rows/month in `attempts`/`deliveries`) should revisit ADR 0007 partitioning or dedicated queue storage once PostgreSQL VACUUM/index maintenance approaches IOPS limits.
