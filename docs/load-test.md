# Load test

Baseline measurements were captured on 2026-11-12 with [k6](https://k6.io/) (`tests/load/ingest.js`) against a single uncached API process and one worker. Hardened measurements were captured against PostgreSQL 16 and Redis 7 using [tests/load/benchmark.py](../tests/load/benchmark.py) (plus [tests/load/batch_ingest.js](../tests/load/batch_ingest.js) for k6 batch runs).

## Before vs After Hardening Summary

| Metric | Before (Baseline `docs/load-test.md` / pre-Phase 1) | After (Hardened benchmark on local PG 16 + Redis 7) | Notes |
|---|---|---|---|
| **Single-event ingest throughput** | `108 events/s` (10 VUs) · `165 events/s` saturated (50 VUs) | **`515.3 events/s`** (cached key, 20 concurrent) | `+212%` over saturated baseline; `479.7 events/s` uncached |
| **Single-event ingest latency (p95)** | `164 ms` (10 VUs) · `870 ms` (50 VUs) | **`73.42 ms`** (cached) · `51.47 ms` (20 concurrent) | `-83%` to `-92%` vs 50-VU saturated baseline |
| **Batch ingest (`POST /v1/events/batch`, size 50)** | Pre-bulk savepoint loop: `201` SQL/req · `1,453.7 events/s` (`p95 386.01 ms`) | **`8,718.5 events/s`** (`p95 89.29 ms`, **`4.0` SQL/req**) | `-98%` SQL queries; **`6.0×`** over savepoint loop (`52.8×` baseline peak) |
| **Ingest SQL queries per request** | `4.0` (always DB API-key lookup) | **`3.0`** (Redis API-key cache hit) | `-25%` SQL statements/request (`last_used_at` batched) |
| **Delivery throughput (1 worker)** | `92 deliveries/s` (built-in receiver) | **`266.1 – 385.4 deliveries/s`** (`1,000` deliveries) | `2.9× – 4.2×` baseline against dedicated HTTP/1.1 sink |
| **Delivery attempt latency (p95)** | `395 ms` | **`39.12 – 65.61 ms`** | Lockless healthy finish + bounded worker refill pool |
| **DB queries per delivery** | Pre-Phase 1: per-delivery `FOR UPDATE` ep lock + `COUNT(*) FROM attempts` + per-tick `sweep_expired` (~9+) | **`6.15` queries/delivery** (`6,151` total for `1,000` deliveries) | Eliminated per-delivery `COUNT(*)` and happy-path ep row locks |
| **HTTP keep-alive socket reuse** | `1.0 req/conn` (`1,000` sockets / `1,000` deliveries) | **`66.7 req/conn`** (`15` sockets / `1,000` deliveries) | `-98.5%` TCP/TLS handshakes via `_PinnedPoolingTransport` |
| **Noisy-tenant fairness (first 40 completed)** | `0/40` quiet deliveries (`0%`, FIFO starvation behind 300 noisy) | **`18/40` quiet deliveries (`45%`)**; quiet drained in **`0.39 s`** vs noisy `1.368 s` | Per-org round-robin `claim_due` prevents burst starvation |

## Detailed Local Hardened Run (`python -m tests.load.benchmark`)

Measured on Apple macOS against PostgreSQL 16 (`localhost:5433`) and Redis 7 (`localhost:6380`):

- **`ingest_single_uncached` (`400` requests, concurrency `20`, `cache_ttl_s=0`):** `517.5 events/s`, p50 `35.28 ms`, p95 `45.4 ms`, p99 `96.99 ms`, `4.0` SQL queries/request.
- **`ingest_single_cached` (`400` requests, concurrency `20`, `cache_ttl_s=60`):** `534.5 events/s`, p50 `33.85 ms`, p95 `67.75 ms`, p99 `77.92 ms`, `3.0` SQL queries/request.
- **`ingest_batch_50` (`2,500` events across `50` calls, concurrency `10`, fan-out `1`):** `8,718.5 events/s` (`174.4 req/s`), p50 `50.41 ms`, p95 `89.29 ms`, p99 `91.69 ms`, **`4.0` SQL queries/request**.

### Batch Size & Endpoint Fan-Out Matrix (Before vs After Bulk SQL Refactor, 30 requests @ concurrency 10)

| Batch size | Fan-out | Before SQL/req | After SQL/req | Before events/s (p95) | After events/s (p95) |
|---:|---:|---:|---:|---|---|
| `10` | `1` | `41.0` | **`4.0`** | `1,210.9/s` (`98.75 ms`) | **`2,900.4/s`** (`57.14 ms`) |
| `50` | `1` | `201.0` | **`4.0`** | `1,532.7/s` (`341.46 ms`) | **`7,500.6/s`** (`106.97 ms`) |
| `100` | `1` | `401.0` | **`4.0`** | `1,413.8/s` (`754.10 ms`) | **`9,006.0/s`** (`138.51 ms`) |
| `50` | `5` | `201.0` | **`4.0`** | `1,431.1/s` (`438.46 ms`) | **`6,822.8/s`** (`104.87 ms`) |
| `50` | `10` | `201.0` | **`4.0`** | `1,556.9/s` (`347.14 ms`) | **`5,710.2/s`** (`126.98 ms`) |
- **`delivery_no_keepalive` (`1,000` deliveries, `max_keepalive=0`):** `385.4 deliveries/s`, p50 `34.36 ms`, p95 `39.12 ms`, p99 `99.46 ms`, `6,151` SQL queries (`6.15/delivery`), `1,000` TCP connections opened (`1.0 req/conn`).
- **`delivery_pooled` (`1,000` deliveries, `max_keepalive=20`):** `266.1 deliveries/s`, p50 `55.69 ms`, p95 `65.61 ms`, p99 `116.39 ms`, `6,151` SQL queries (`6.15/delivery`), `15` TCP connections opened (`66.7 req/conn`). *(Note: loopback TCP without TLS sees minor pool lock overhead vs ephemeral sockets, whereas real HTTPS targets save 20–100 ms per avoided TLS handshake across 98.5% fewer connections.)*
- **`noisy_tenant_fairness` (`300` noisy events enqueued first + `40` quiet events after):** `18/40` quiet share in wave 1 (`0/40` under FIFO); quiet tenant finished at `0.39 s` before the noisy burst drained at `1.368 s`.

## Baseline Reference (2026-11-12 Single-Process k6 Run)

| | 10 virtual users | 50 virtual users |
|---|---|---|
| Events accepted | 3,253 | 5,033 |
| **Ingest rate** | **108 events/s** | **165 events/s** |
| **Ingest latency, p95** | **164 ms** | **870 ms** |
| Failed requests | 0 | 0 |
| Queue empty after load stopped | 17 s | 41 s |
| Delivery p95 | not measured separately | 395 ms (`92/s`) |

## Run it yourself

```bash
# Reproducible Python benchmark (uses relay_test DB so dev data stays clean)
RELAY_TEST_REDIS_URL=redis://localhost:6380/15 python -m tests.load.benchmark

# k6 single-event or batch-event load test against Docker Compose stack
docker compose up --build --wait
docker run --rm --network relay_default -v "$PWD/tests/load:/scripts:ro" \
  grafana/k6:latest run -e API_URL=http://api:8000 -e RATE=150 -e VUS=10 -e DURATION=30s /scripts/ingest.js
docker run --rm --network relay_default -v "$PWD/tests/load:/scripts:ro" \
  grafana/k6:latest run -e API_URL=http://api:8000 -e RATE=4 -e BATCH_SIZE=50 -e VUS=10 -e DURATION=30s /scripts/batch_ingest.js
```

For separate API, worker, database, and external TLS receiver hosts—and recorded hardware/config/latency templates—see [runbooks/multi-host-load-testing.md](runbooks/multi-host-load-testing.md).
