# 0003. No ordering guarantee between events

- **Status:** accepted
- **Date:** 2027-01-01 (baseline in `da52c5c`)

## Context

Multiple worker processes claim due webhook deliveries concurrently and dispatch outbound HTTPS POSTs in parallel across heterogeneous receiver latencies, retry backoffs, rate limits, and scheduled `deliver_at` timestamps. Strict FIFO delivery per endpoint or partition would force head-of-line blocking: a single timed-out or failing event would stall every subsequent event for that endpoint (and, depending on scheduling, other traffic on that worker).

Note on historical evidence: Repository history begins at `da52c5c`. Any pre-baseline customer or domain trade-off notes not captured in `README.md`, `relay/worker/claim.py`, or `relay/worker/loop.py` are unknown.

## Evidence in code and git history

- **`README.md` (`Guarantees`):** Explicitly documents **"No ordering guarantee: Deliveries for different events can arrive in any order, and a retry can arrive after a later event. Use the event's timestamp or your own sequence numbers if order matters."**
- **`relay/worker/loop.py`:** `DeliveryWorker` maintains a concurrent pool of up to `concurrency` tasks and refills freed slots immediately without synchronizing completions across deliveries.
- **`relay/worker/claim.py` & `relay/domain/backoff.py`:** Failed deliveries are pushed back with jittered delays (`30s`, `2m`, `10m`, ...) while later pending events for the same endpoint remain eligible immediately (unless the circuit breaker opens or a per-endpoint rate limit applies).
- **`3b0c0a2` (`deliver_at` scheduling):** Events may also specify future `deliver_at` timestamps, further decoupling enqueue order from delivery order.
- **`relay/services/events.py` / `relay/worker/deliver.py`:** Outbound payloads include the event timestamp (`created_at`) so receivers needing ordered state reconstruction can compare timestamps or sequence fields.

## Options considered

1. **Unordered concurrent delivery per eligible endpoint (implemented):** Eliminates head-of-line blocking when one event retries or one receiver hangs; maximizes worker utilization.
2. **Strict per-endpoint FIFO queue / in-flight lock of 1 per endpoint (not chosen):** One failing attempt would block all later events for up to 31 hours of retry backoff unless retries were dropped or diverted cleanly—reducing throughput and complicating dead-letter progression. Exact pre-baseline discussion is unknown beyond what is documented in `README.md`.

## Decision

Relay does not guarantee FIFO delivery order across events or across retries and replays; workers process eligible deliveries concurrently and schedule retries independently.

## Consequences

- **Easier:** Higher concurrency and zero head-of-line stall across retries, slow responses, or scheduled `deliver_at` jobs.
- **Harder:** Subscribers consuming order-sensitive workflows must order or deduplicate state transitions using payload timestamps or domain sequence numbers instead of HTTP arrival order.
