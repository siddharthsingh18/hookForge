# Runbook: Multi-Host Load Testing (`ingest.js` and `batch_ingest.js`)

This runbook documents running [tests/load/ingest.js](../../tests/load/ingest.js) and [tests/load/batch_ingest.js](../../tests/load/batch_ingest.js) against **separate API, worker, database, and TLS receiver hosts**.

> [!IMPORTANT]
> Multi-host benchmark cells below are left explicitly as **Not yet measured** until executed against physically separated hosts. Single-host Docker Compose smoke numbers are recorded separately and do not substitute for multi-host TLS measurements.

## 1. Host Topology & Prerequisites

| Role | Service / Endpoint | Requirements before test |
|---|---|---|
| **Load Runner** | `grafana/k6:latest` | Network reachability to `API_URL`, optional `RECEIVER_HEALTH_URL`, and optional collector/worker `/metrics` |
| **API Host** | `python -m relay.api` (behind TLS proxy / Caddy) | `/readyz` returns `{"database":"ok","redis":"ok"}`; `RELAY_TRUSTED_PROXY_CIDRS` configured if proxied |
| **Worker + Collector Host(s)** | `python -m relay.worker`, `python -m relay.collector` | `:9100/metrics` and `:9101/metrics` protected in production via `RELAY_METRICS_AUTH_TOKEN` / `RELAY_METRICS_ALLOW_CIDRS` |
| **Database + Redis Hosts** | PostgreSQL 16 + Redis 7 | Pre-migrated via `python -m relay.db.migrate`; connection pools sized for `API_WORKERS + WORKERS * WORKER_CONCURRENCY` |
| **TLS Receiver Host** | `https://<receiver-host>/hook` | Must resolve to a **public** IP when `RELAY_ENVIRONMENT=production` (worker SSRF policy rejects private/loopback IPs and redirects) with a valid CA-trusted certificate |

Rate limits and plan quotas (`config.py` defaults):
- `RELAY_INGEST_ORG_RATE_LIMIT_PER_SEC=500.0`, `RELAY_INGEST_KEY_RATE_LIMIT_PER_SEC=250.0`, `RELAY_MAX_QUEUED_DELIVERIES_PER_ORG=100000`, `RELAY_PLAN_FREE_MONTHLY_EVENTS=100000`.
- For unthrottled capacity tests, either raise/disable limits in staging or pace `k6` below the key cap using `RATE=<req/s>` (`constant-arrival-rate`). Watch `http_429_rate_limited` in k6 output to avoid mistaking rate limiting for server errors.

## 2. Environment Variables (`tests/load/lib.js`)

| Variable | Purpose |
|---|---|
| `API_URL` (or `BASE_URL`) | External API origin, e.g. `https://api.relay.example` |
| `RECEIVER_URL` | External TLS webhook target on the receiver host (`https://rx.example/hook`). Omit to use hookForge's built-in `/v1/receivers` |
| `RECEIVER_HEALTH_URL` | Optional pre-flight GET URL on the receiver host verified before injecting load |
| `API_KEY` | Pre-provisioned Bearer key (`events:write`), bypassing `/v1/auth/register` |
| `AUTH_EMAIL`, `AUTH_PASSWORD`, `ORG_ID`, `SESSION_TOKEN` | Log in to an existing org instead of registering a new one |
| `COLLECTOR_METRICS_URL`, `WORKER_METRICS_URLS`, `METRICS_BEARER_TOKEN` | Pre/post scrape URLs and Bearer token for protected metrics servers |
| `WAIT_FOR_DRAIN`, `DRAIN_TIMEOUT_SECONDS`, `CLEANUP_ENDPOINT` | Wait for queue depth `0` in `teardown()` and remove temporary endpoint |
| `RATE`, `TIME_UNIT`, `VUS`, `MAX_VUS`, `DURATION`, `BATCH_SIZE`, `PAYLOAD_BYTES` | Load profile sizing |
| `INSECURE_SKIP_TLS_VERIFY` | Set `"true"` only if k6 hits staging self-signed TLS certs |
| `HOST_API`, `HOST_WORKER`, `HOST_DB`, `HOST_RECEIVER`, `SUMMARY_JSON` | Metadata labels and structured JSON summary output path |

## 3. Running Multi-Host Benchmarks

```bash
# Single-event ingest against dedicated API, Worker, DB, and TLS receiver hosts
k6 run \
  -e API_URL=https://api.staging.example \
  -e RECEIVER_URL=https://receiver.staging.example/webhook \
  -e RECEIVER_HEALTH_URL=https://receiver.staging.example/healthz \
  -e AUTH_EMAIL=load@example.com \
  -e AUTH_PASSWORD='<LOAD_TEST_PASSWORD>' \
  -e COLLECTOR_METRICS_URL=https://collector.internal.example/metrics \
  -e WORKER_METRICS_URLS=http://worker-1.internal.example:9100/metrics \
  -e METRICS_BEARER_TOKEN='<METRICS_TOKEN_PLACEHOLDER>' \
  -e WAIT_FOR_DRAIN=true \
  -e CLEANUP_ENDPOINT=true \
  -e RATE=200 -e VUS=25 -e DURATION=60s \
  -e HOST_API="<instance-type>" -e HOST_WORKER="<instance-type>" \
  -e HOST_DB="<instance-type>" -e HOST_RECEIVER="<instance-type>" \
  -e SUMMARY_JSON=/tmp/relay-ingest-summary.json \
  tests/load/ingest.js

# Batch ingest (50 events/request) against the same topology
k6 run \
  -e API_URL=https://api.staging.example \
  -e RECEIVER_URL=https://receiver.staging.example/webhook \
  -e BATCH_SIZE=50 -e RATE=20 -e VUS=20 -e MAX_VUS=50 -e DURATION=60s \
  -e SUMMARY_JSON=/tmp/relay-batch-summary.json \
  tests/load/batch_ingest.js
```

## 4. Recorded Results Log

| Run type | Date | Hardware & Topology | Config | Throughput | p95 Latency | Errors |
|---|---|---|---|---|---|---|
| **Multi-host (`ingest.js` across separate API / Worker / DB / TLS Receiver hosts)** | _Not yet run_ | _Pending separate host run (`HOST_API`, `HOST_WORKER`, `HOST_DB`, `HOST_RECEIVER`)_ | _Pending_ | _Not measured_ | _Not measured_ | _Not measured_ |
| **Multi-host (`batch_ingest.js` across separate API / Worker / DB / TLS Receiver hosts)** | _Not yet run_ | _Pending separate host run_ | _Pending_ | _Not measured_ | _Not measured_ | _Not measured_ |
| **Local Compose smoke verification (`ingest.js`)** | 2027-01-01 | Single Apple macOS host, Docker Compose (`api` w=2, `worker`, `collector`, PG 16, Redis 7, built-in receiver) | `RATE=150/s`, `VUS=10`, `DURATION=3s`, `WAIT_FOR_DRAIN=true` | `451` events accepted (`86.78 events/s` incl. setup/drain window; `150.00 iters/s` load phase) | `11.56 ms` | `0.00%` HTTP failed, `0` rate-limited (`429`) |
| **Local Compose smoke verification (`batch_ingest.js`)** | 2027-01-01 | Single Apple macOS host, Docker Compose (`api` w=2, `worker`, PG 16, Redis 7, built-in receiver) | `RATE=4/s`, `BATCH_SIZE=50`, `VUS=4`, `DURATION=3s`, `WAIT_FOR_DRAIN=true` | `650` events accepted (`153.70 events/s` incl. setup/drain window; `4.00 batches/s` load phase) | `111.44 ms` | `0.00%` HTTP failed, `0` rate-limited (`429`) |
