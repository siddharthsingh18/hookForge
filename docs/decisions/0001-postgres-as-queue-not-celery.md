# 0001. Postgres as the queue, not Celery

- **Status:** accepted
- **Date:** 2027-01-01 (baseline in `da52c5c`; hardened in `f32c981`–`0008`)

## Context

Relay ingests webhook events (`events`), fans them out to matching active/paused endpoints (`deliveries`), and dispatches outbound HTTP calls asynchronously in separate worker processes (`python -m relay.worker`). Because every event and its initial delivery rows must become durable together without losing messages between database commit and queue publish, queue durability and claim safety are central constraints.

Note on historical evidence: Repository git history begins at the squashed baseline commit `da52c5c`. Pre-baseline discussions comparing Celery against other brokers (RabbitMQ, SQS, Redis Streams) are not preserved in git history, so the original reasons for rejecting Celery beyond what is documented in the codebase are unknown.

## Evidence in code and git history

- **`relay/services/events.py`:** `create_event` inserts the `Event` row and one `Delivery` row per subscribed endpoint in a single PostgreSQL transaction (transactional outbox), explicitly noting that "save, then publish to a queue" loses messages on crash between steps.
- **`relay/worker/claim.py`:** Workers poll `deliveries` using `FOR UPDATE SKIP LOCKED` with time-bounded leases (`locked_until`, `locked_by`) and recover expired leases via `sweep_expired`. Commits happen before any outbound HTTP I/O so slow receivers never hold database connections.
- **`README.md` (`Features`, `Architecture`):** Summarizes the choice directly: Redis (`redis:7`) is used for ephemeral/coordination state (rate-limit token buckets, cached API keys/stats), while PostgreSQL remains the durable queue and dead-letter store.
- **Hardening evolution (`f32c981`, `6792af9`, `61e7163`, `c7222e6`, `0008`):** Rather than replacing PostgreSQL, Phase 1 kept the transactional outbox and added fair per-org/endpoint `row_number()` claiming, cooled open-breaker skipping, bounded worker refill pools, heartbeat lease renewal, and `total_attempts` denormalization.

## Options considered

1. **PostgreSQL transactional outbox + `FOR UPDATE SKIP LOCKED` worker polling (implemented):** Single ACID write for event + deliveries; zero broker-to-DB drift; replay/dead-letter filtering uses standard SQL. Trade-off: polling latency, index bloat/vacuum load under high churn (triggering ADR 0007 at scale).
2. **Celery (or external task broker) backed by Redis/AMQP (not chosen):** Mentioned in `docs/decisions/README.md` as the alternative not taken; exact pre-baseline evaluation criteria beyond dual-write loss avoidance in `relay/services/events.py` are unknown from repo history.

## Decision

Store queued deliveries in PostgreSQL (`deliveries`) written in the same transaction as `events`, and claim batches concurrently across worker processes with `FOR UPDATE SKIP LOCKED` leases.

## Consequences

- **Easier:** Atomic event + delivery durability, straightforward SQL dead-letter inspection/bulk replay, and horizontal worker scaling without managing RabbitMQ or Celery result backends.
- **Harder:** High churn requires careful index design, lease recovery sweeps, lock-free happy paths, and (if table volume crosses thresholds in ADR 0007) time partitioning.
