# 0002. At-least-once delivery, not exactly-once

- **Status:** accepted
- **Date:** 2027-01-01 (baseline in `da52c5c`)

## Context

Webhook delivery spans two independent systems without distributed two-phase commit: Relay's PostgreSQL queue and arbitrary external HTTP endpoints over the public internet. A network reset after the receiver commits side effects—or a worker crash between receiving an HTTP response and committing the `attempts` / `deliveries` update—can leave Relay uncertain whether the receiver processed the request.

Note on historical evidence: Repository history begins at `da52c5c`. Pre-baseline product discussions are unavailable; the rationale below reflects the docstrings, code, retry policy, and tests already present in the baseline codebase.

## Evidence in code and git history

- **`README.md` (`Guarantees`) & `relay/worker/claim.py`:** Guarantees are explicitly **at-least-once** delivery per subscribed endpoint. Crashed workers stop renewing `locked_until` leases; `sweep_expired` (coordinated under `_SWEEP_LOCK_KEY` since `f32c981`) re-queues expired `in_flight` rows so no delivery is silently dropped.
- **`relay/domain/backoff.py`:** `ScheduleBackoff` retries failed deliveries 7 times (`(0, 30, 120, 600, 3600, 21600, 86400)` seconds, +/-20% jitter, honoring `Retry-After` up to 1 hour) before moving exhausted deliveries to `dead` for manual replay.
- **`relay/worker/deliver.py`:** Splits each attempt into `prepare` -> HTTP `send` (no DB TX held) -> `record`. Rate-limit and circuit-breaker postponements reset `status` without incrementing `attempts`.
- **`relay/domain/signing.py`, `relay/worker/deliver.py` & `relay/services/events.py`:** Outbound requests always set a stable `webhook-id` header (`str(event.id)`, preserved across retries and replays) so receivers can deduplicate retries cleanly, while API ingestion pairs `Idempotency-Key` (`uq_events_org_id_idempotency_key`) on the ingress boundary.

## Options considered

1. **At-least-once delivery with `webhook-id` receiver deduplication + lease recovery (implemented):** Ensures accepted events are delivered or surface cleanly in dead letters without impossible cross-HTTP distributed transactions.
2. **At-most-once / fire-and-forget or attempted "exactly-once" HTTP delivery (not chosen):** Skipping retries drops events on transient receiver faults; claiming exactly-once HTTP delivery across untrusted customer servers is impossible without receiver cooperation and distributed consensus.

## Decision

Guarantee at-least-once webhook delivery via lease-backed PostgreSQL state transitions and jittered retries, paired with immutable `webhook-id` headers so receivers can implement idempotent consumers.

## Consequences

- **Easier:** Crash recovery is safe by construction—workers can restart or be scaled arbitrarily without losing queued deliveries.
- **Harder:** Customer endpoints must treat deliveries as idempotent using `webhook-id` because lease expiry after a post-response crash or network timeout can produce a duplicate HTTP POST.
