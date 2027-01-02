# <img src="docs/images/logo.svg" alt="" width="36" height="36" align="top"> hookForge

Reliable, signed webhook delivery: a transactional outbox, retries with backoff, a dead-letter queue and replay.

[![CI](https://github.com/siddharthsingh18/hookForge/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/siddharthsingh18/hookForge/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
![Python 3.13](https://img.shields.io/badge/python-3.13-3776AB.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-PostgreSQL%2016%20%C2%B7%20Redis%207-009688.svg)
![React 19](https://img.shields.io/badge/react-19-61DAFB.svg)
![TypeScript](https://img.shields.io/badge/typescript-strict-3178C6.svg)

Your app sends hookForge an event with one HTTP call. hookForge stores it, signs it and delivers it to every endpoint your customers have registered. If an endpoint is down, hookForge retries on a schedule, stops hammering it with a circuit breaker, and keeps what still fails in a dead-letter queue until you replay it.

**Live demo:** [relay-3y3s.onrender.com](https://relay-3y3s.onrender.com) (public demo account, details on the sign-in page)

## Watch the demo

https://github.com/user-attachments/assets/210d8f91-fea9-472b-aa06-d9f3f394cdb4

## The delivery map

![The delivery map on the Overview](docs/images/delivery-map.gif)

<sub>Every delivery travels as a packet from your app, through hookForge, to each endpoint.</sub>

## Contents

- [Watch the demo](#watch-the-demo)
- [Features](#features)
- [Architecture](#architecture)
- [The life of one delivery](#the-life-of-one-delivery)
- [Guarantees](#guarantees)
- [Quick start](#quick-start)
- [Sending events and verifying signatures](#sending-events-and-verifying-signatures)
- [Development](#development)
- [Tests and CI](#tests-and-ci)
- [Observability](#observability)
- [Load test](#load-test)
- [Security](#security)
- [Project layout](#project-layout)
- [Licence](#licence)

## Features

- **Transactional outbox.** An event and its deliveries are written in one database transaction, so an accepted event is never lost between "saved" and "queued".
- **Postgres as the queue.** Workers claim deliveries with `FOR UPDATE SKIP LOCKED` and a lease, so any number of workers can run side by side and a crashed worker's work is picked up again.
- **Retries with jitter.** Seven attempts over about 31 hours, each delay moved by up to ±20%. A receiver's `Retry-After` header is respected, up to one hour.
- **Circuit breaker per endpoint.** After 5 failures in a row the endpoint is paused for 60 seconds, then one probe decides whether it opens or closes. Deliveries wait while it is open; they do not use up attempts.
- **Rate limit per endpoint.** An optional token bucket in Redis, shared by all workers, so a receiver that comes back after an outage is not flooded.
- **Event types.** Each endpoint subscribes to the event types it wants; an empty list means all of them.
- **Dead-letter queue and replay.** Replay one delivery or every dead delivery matching a filter.
- **Standard Webhooks signatures.** HMAC-SHA256 over id, timestamp and body, with secret rotation that keeps the old secret valid for 24 hours.
- **SSRF protection.** Every resolved address is checked, the connection is pinned to the checked IP, and redirects are never followed.
- **Idempotent ingestion.** Send the same `Idempotency-Key` twice and you get the original event back, not a duplicate.
- **Teams.** Organisations with owner, developer and viewer roles, invitations by link, and an audit log.
- **Built-in test receivers.** Endpoints you can point at that always succeed, fail, rate-limit, respond slowly or never respond.
- **Dashboard.** A live delivery map, delivery history with a retry timeline, a dead-letter queue, a live feed over server-sent events, light and dark themes.
- **Observability.** Prometheus metrics, alert rules with runbooks and unit tests, a Grafana dashboard, and OpenTelemetry traces that follow one webhook from the API call to the outbound request.

## Architecture

```mermaid
flowchart LR
    app([Your app]) -- "POST /v1/events<br/>API key + Idempotency-Key" --> api[API<br/>FastAPI]
    dash([Dashboard<br/>React]) -- "/v1 + live feed (SSE)" --> api

    api -- "one transaction:<br/>event + a delivery<br/>per endpoint" --> q[("PostgreSQL<br/>events · deliveries (the queue) · attempts")]

    q -- "claim due rows<br/>FOR UPDATE SKIP LOCKED<br/>+ 60 s lease" --> w[Workers]
    w -- "token bucket<br/>per endpoint" --> r[(Redis)]
    w --> cb{Circuit breaker<br/>per endpoint}
    cb -- "closed or probe" --> s[Sender<br/>SSRF check · IP-pinned<br/>signed · no redirects]
    cb -. "open: wait,<br/>no attempt used" .-> q
    s -- "HTTPS + webhook-signature" --> ep([Customer endpoints])
    s -- "attempt result:<br/>succeeded, retry later,<br/>or dead after attempt 7" --> q
    api -- "replay dead letters" --> q

    subgraph obs [Observability]
        direction TB
        prom[Prometheus + alerts] --> graf[Grafana]
        jaeger[Jaeger traces]
    end
    api -. metrics, traces .-> obs
    w -. metrics, traces .-> obs
```

**API** ([relay/api](relay/api)). FastAPI (`python -m relay.api`). It authenticates the request (Redis-cached API keys with Postgres fallback, or revocable JWT sessions with optional TOTP MFA), enforces rate limits and plan quotas, and writes outbox rows. It runs independently scalable worker processes and never calls a customer's server inline.

**Outbox, batch ingestion, and fair queue** ([relay/services/events.py](relay/services/events.py), [relay/worker/claim.py](relay/worker/claim.py)). `POST /v1/events` and `POST /v1/events/batch` insert events and `deliveries` rows (including wildcard `event_types`, `raw_payload`, `custom_headers`, and `deliver_at`) in one transaction. Workers claim due rows fairly across organisations and endpoints with `FOR UPDATE SKIP LOCKED`, skip cooling breakers/throttled endpoints, cap recovery probes, and renew leases during long batches.

**Workers & pooled IP-pinned sender** ([relay/worker](relay/worker), [relay/worker/sender.py](relay/worker/sender.py)). A bounded asyncio pool refills as deliveries finish, validates SSRF policy on DNS results, connects via per-`(scheme, host, port, vetted_ip)` keep-alive pools (`_PinnedPoolingTransport`), fails over across alternate vetted IPs, and sends Standard Webhooks HMAC signatures without redirects. Auto-disable handles `410 Gone` and prolonged failures, while transactional `EmailOutbox` delivers team invites and owner alerts asynchronously.

**Rate limit and circuit breaker** ([relay/domain/rate_limit.py](relay/domain/rate_limit.py), [relay/domain/circuit_breaker.py](relay/domain/circuit_breaker.py)). Weighted token buckets in Redis share per-key, per-org, and per-endpoint rate limits across processes without consuming retry attempts, while lockless healthy completion and a persisted `total_attempts` counter cut DB overhead per delivery.

**Observability & Operations** ([relay/collector.py](relay/collector.py), [relay/db/migrate.py](relay/db/migrate.py), [infra/observability](infra/observability)). Migrations run under a session-level PostgreSQL advisory lock as a pre-deploy step; API workers aggregate Prometheus counters/histograms via `PROMETHEUS_MULTIPROC_DIR`; a dedicated queue collector (`python -m relay.collector`) serves cluster-wide lag and breaker gauges; Grafana and OpenTelemetry complete the stack.

## The life of one delivery

```mermaid
sequenceDiagram
    autonumber
    participant App as Your app
    participant API
    participant DB as PostgreSQL
    participant W as Worker
    participant R as Redis
    participant E as Customer endpoint

    App->>API: POST /v1/events (Idempotency-Key)
    API->>DB: BEGIN: insert event + one delivery per endpoint, COMMIT
    API-->>App: 201 {id} (200 with the original if the key repeats)

    loop every second
        W->>DB: claim due deliveries (FOR UPDATE SKIP LOCKED), set 60 s lease
    end
    W->>R: take a token, check the circuit breaker
    W->>W: resolve host, SSRF check, sign {id}.{timestamp}.{body}
    W->>E: POST to the checked IP (no redirects)

    alt 2xx
        E-->>W: 200
        W->>DB: record attempt, status = succeeded
    else error, timeout or non-2xx
        E-->>W: 500 / timeout
        W->>DB: record attempt, retry after 30 s, 2 min, 10 min, 1 h, 6 h, 24 h (±20%)
        Note over W,DB: after attempt 7 the delivery is dead-lettered
    end

    App->>API: POST /v1/deliveries/{id}/replay
    API->>DB: status = pending, attempts start again
```

## Guarantees

| Guarantee | What it means | Where it is enforced |
|---|---|---|
| **At-least-once delivery** | An accepted event is delivered to each subscribed endpoint at least once. A receiver can see the same message twice (for example, if a worker crashes after sending but before recording the result), so receivers should drop duplicates by `webhook-id`. | [claim.py](relay/worker/claim.py) (leases and sweep); load test: 8,286 in, 8,286 delivered once |
| **No ordering guarantee** | Deliveries for different events can arrive in any order, and a retry can arrive after a later event. Use the event's timestamp or your own sequence numbers if order matters. | by design: workers send in parallel and retry independently |
| **Idempotent ingestion** | The same `Idempotency-Key` returns the original event (200) instead of creating another; the same key with a different body is refused (409). | [api/events.py](relay/api/events.py) |
| **One active claim per delivery** | Two workers never send the same delivery at the same time. | `FOR UPDATE SKIP LOCKED` plus a status check in the claim, [claim.py](relay/worker/claim.py) |
| **Retry schedule** | 7 attempts: immediately, then 30 s, 2 min, 10 min, 1 h, 6 h and 24 h later, each ±20%. A `Retry-After` header is honoured up to 1 hour. Then the delivery is dead-lettered. Configurable with `RELAY_RETRY_SCHEDULE_SECONDS`. | [backoff.py](relay/domain/backoff.py) |
| **Signed requests** | Every request carries `webhook-id`, `webhook-timestamp` and `webhook-signature: v1,<base64 HMAC-SHA256>` over `{id}.{timestamp}.{body}` ([Standard Webhooks](https://www.standardwebhooks.com)). | [signing.py](relay/domain/signing.py) |
| **Secret rotation overlap** | After a rotation, requests are signed with both the new and the old secret for 24 hours (`RELAY_SECRET_ROTATION_OVERLAP_HOURS`), so receivers can switch without dropping any. | [services/endpoints.py](relay/services/endpoints.py) |

## Quick start

Requirements: Docker Desktop.

```bash
docker compose up --build
```

| Service  | Address |
|----------|---------|
| Dashboard | http://localhost:8080 |
| API      | http://localhost:8000 (interactive docs at http://localhost:8000/docs) |
| Postgres | `localhost:5433`, user/password/database `relay` |
| Redis    | `localhost:6379` |
| Grafana  | http://localhost:3000 (the "hookForge overview" dashboard, no login locally) |
| Prometheus | http://localhost:9090 (alerts under Alerts) |
| Jaeger   | http://localhost:16686 (traces) |

Postgres is published on host port 5433, not 5432, so it never clashes with a Postgres you may already have installed. If a port is already taken on your machine, pick another with `RELAY_API_HOST_PORT`, `RELAY_POSTGRES_HOST_PORT` or `RELAY_REDIS_HOST_PORT` (in `.env` or the environment), for example `RELAY_API_HOST_PORT=8001 docker compose up`. The API port is published on this machine only (`127.0.0.1`); visitors reach the API through the dashboard's address.

### Demo data

```bash
docker compose exec api python -m relay.seed
```

This creates an organisation called "hookForge Demo" with an owner account, an API key, two test receivers (one that accepts webhooks, one that fails) with an endpoint pointing at each, and five sample events. Log in at http://localhost:8080 as `demo@example.com` with the password in `RELAY_DEMO_PASSWORD` (`relay-demo-account` unless you change it). Running it again changes nothing; if something was deleted, it is put back. It never prints a secret.

### Housekeeping

The worker also runs two background jobs:

- **Retention:** events older than `RELAY_RETENTION_DAYS` (30) are deleted with their deliveries and attempts, in small batches. An event with a delivery still pending, in flight or retrying is never deleted.
- **Demo reset** (only when `RELAY_DEMO_MODE=true`, for a public demo): once a day at `RELAY_DEMO_RESET_HOUR_UTC` (03:00 UTC), all data is deleted and the demo is seeded again. It runs once a day however many workers there are.

Sign-up is limited per client address (`RELAY_REGISTRATIONS_PER_HOUR`, 10 by default); over the limit, the API answers 429 with a `Retry-After` header.

Check it's up:

```bash
curl http://localhost:8000/readyz
# {"status":"ok","checks":{"database":"ok","redis":"ok"}}
```

## Sending events and verifying signatures

Create an API key on the dashboard's **API keys** page, then:

```bash
curl -X POST http://localhost:8000/v1/events \
  -H "Authorization: Bearer $RELAY_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-42-paid" \
  -d '{"type": "order.paid", "payload": {"order_id": 42, "amount": 1999}}'
```

### API

All routes are under `/v1`; the full schema is at `/docs`. Sending events uses an API key (`Authorization: Bearer <key>`). Everything else is for people: a session cookie from `/v1/auth/login` (or the same token as a Bearer header), with the organisation chosen by `X-Org-ID`. Viewers can read; owners and developers can make changes; managing the organisation and its members is for owners.

| Area | Routes | Auth |
|---|---|---|
| Events | `POST /events`, `GET /events`, `GET /events/{id}` | API key to send; session to read |
| Endpoints | `GET/POST /endpoints`, `GET/PATCH/DELETE /endpoints/{id}`, `POST /endpoints/{id}/pause`, `/resume`, `/rotate-secret`, `/test`, `GET /endpoints/health` | session |
| Deliveries | `GET /deliveries`, `GET /deliveries/{id}`, `POST /deliveries/{id}/replay`, `POST /deliveries/replay` (bulk, by filter) | session |
| Live feed | `GET /stream/deliveries` (server-sent events) | session |
| Stats | `GET /stats/overview` | session |
| API keys | `GET/POST /api-keys`, `DELETE /api-keys/{id}` | session (owner or developer) |
| Test receivers | `GET/POST /receivers`, `PATCH/DELETE /receivers/{id}` | session |
| Auth | `POST /auth/register`, `/login`, `/refresh`, `/logout`, `GET /auth/me` | none / session |
| Organisation and team | `GET /orgs`, `PATCH /orgs/current`, members and invitations under `/orgs/current/…`, `GET/POST /invitations/{token}` | session |
| Health | `GET /healthz`, `GET /readyz`, `GET /metrics` | none |

### Verifying a webhook

The secret is shown once when you create an endpoint (`whsec_…`). Check the timestamp, recompute the signature and compare it in constant time. During a rotation the header carries two signatures; accept either.

Python:

```python
import base64, hashlib, hmac, time


def verify(secret: str, headers: dict, body: bytes, tolerance: int = 300) -> bool:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    msg_id, ts = headers["webhook-id"], headers["webhook-timestamp"]
    if abs(time.time() - int(ts)) > tolerance:
        return False
    expected = base64.b64encode(
        hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    return any(
        hmac.compare_digest(sig.partition(",")[2], expected)
        for sig in headers["webhook-signature"].split()
    )
```

Node:

```js
const crypto = require("node:crypto");

function verify(secret, headers, body, tolerance = 300) {
  const key = Buffer.from(secret.replace(/^whsec_/, ""), "base64");
  const id = headers["webhook-id"], ts = headers["webhook-timestamp"];
  if (Math.abs(Date.now() / 1000 - Number(ts)) > tolerance) return false;
  const expected = Buffer.from(crypto.createHmac("sha256", key).update(`${id}.${ts}.${body}`).digest("base64"));
  return headers["webhook-signature"].split(" ").some((s) => {
    const got = Buffer.from(s.split(",")[1] ?? "");
    return got.length === expected.length && crypto.timingSafeEqual(got, expected);
  });
}
```

Both are checked against hookForge's own signer, including during a rotation and with a tampered body. Any [Standard Webhooks library](https://github.com/standard-webhooks/standard-webhooks) works too.

## Development

Requirements: [uv](https://docs.astral.sh/uv/) (it installs the right Python for you) and Docker.

```bash
uv sync                                  # install dependencies into .venv
docker compose up -d postgres redis      # services the tests need
uv run pytest                            # tests
uv run ruff check . && uv run ruff format --check .   # lint and format
uv run mypy                              # type check (strict)
```

The tests build their own `relay_test` database from the migrations on every run, so they never touch your development data.

### Database migrations

`docker compose up` applies migrations automatically before the API and worker start. To work with them by hand:

```bash
uv run alembic upgrade head                               # apply
uv run alembic revision --autogenerate -m "describe it"   # create one after changing relay/db/models.py
```

A test fails if the models and the migrations ever disagree.

Run the API or worker on your machine instead of in Docker (copy `.env.example` to `.env` first):

```bash
uv run uvicorn --factory relay.main:create_app --reload
uv run python -m relay.worker
```

### Dashboard

A React dashboard for watching and fixing deliveries. The Overview draws every delivery as a packet on a live map from your app, through hookForge, to each endpoint.

| Sign in | Overview |
| --- | --- |
| ![The sign-in page](docs/images/login.png) | ![The Overview with demo data](docs/images/overview.png) |
| **A dead-lettered delivery** | **Live feed** |
| ![A delivery with its retry timeline](docs/images/delivery-detail.png) | ![Attempts arriving on the live feed](docs/images/live-feed.png) |

```bash
cd frontend
npm install
npm run dev          # http://localhost:5173, forwards API calls to localhost:8000
npm test             # component and API-client tests
npm run typecheck
```

End-to-end test (a real browser against the whole stack; the override shortens the retry schedule so a failing delivery is dead-lettered in seconds):

```bash
docker compose -f docker-compose.yml -f docker-compose.e2e.yml up --build --wait
cd frontend
npx playwright install chromium   # first time only
npm run e2e
```

## Tests and CI

| Suite | Count | What it covers |
|---|---|---|
| Backend ([tests](tests)) | 683 | unit tests for the pure domain logic (backoff, breaker, token bucket, signing, SSRF, headers, wildcard matching), and integration tests against real Postgres and Redis: claiming under concurrency, lease recovery, bulk batch outbox, replay, auth, MFA, API-key scopes, audit log, and quotas |
| Frontend ([frontend/src](frontend/src)) | 222 | components, pages, lazy-route fallback/recovery, and the API client (Vitest, Testing Library) |
| End-to-end ([frontend/e2e](frontend/e2e)) | 5 | real Chromium browser flows against the whole Docker stack: CSP headers, failing delivery dead-letter & replay, API keys/410 re-enable/audit/usage/MFA, teammate invitation, and tab bar layout |
| Alert rules ([alerts.test.yml](infra/observability/prometheus/alerts.test.yml)) | 7 alerts | `promtool test rules` |

[CI](.github/workflows/ci.yml) runs on every push and pull request: ruff, strict mypy and pytest; typecheck, tests and build for the dashboard; the alert rule tests; a gitleaks secret scan; the Docker image builds; and the end-to-end flows against the composed stack.

## Observability

- **Metrics:** API workers (`python -m relay.api`) expose process HTTP/ingest metrics via `PROMETHEUS_MULTIPROC_DIR`, workers (`python -m relay.worker`) serve delivery counters/histograms on port 9100, and one dedicated queue collector (`python -m relay.collector`) serves cluster-wide queue depth, lag, and open-breaker gauges on port 9101. In production (`RELAY_ENVIRONMENT=production`), `/docs`, `/openapi.json`, and unconfigured `/metrics` fail closed (`404`) across all three servers; configure `RELAY_METRICS_AUTH_TOKEN` (Bearer auth, >=16 chars), `RELAY_METRICS_ALLOW_CIDRS` (network allowlist, no `/0`), or both for defense in depth (see [deployment-and-migrations.md](docs/runbooks/deployment-and-migrations.md)).
- **Traces:** one trace per webhook, from the API request through the SQL statements and the worker to the outbound HTTP call, even when the delivery happens hours later. The trace context is stored on the event row and picked up again by the worker. Every log line carries its `trace_id`. Off unless `RELAY_OTLP_ENDPOINT` is set.
- **Dashboard:** queue lag, queue depth, delivery success rate and duration, ingest rate and API latency, plus dedicated collector health (`relay_collector_up`), collector scrape errors, and auto-disabled endpoint tracking.
- **Alerts** ([rules](infra/observability/prometheus/alerts.yml), with [unit tests](infra/observability/prometheus/alerts.test.yml) that run in CI):

| Alert | Fires when | Runbook |
|---|---|---|
| `RelayQueueLagging` | a deliverable delivery has waited over 5 minutes, for 10 minutes | [queue-lag.md](docs/runbooks/queue-lag.md) |
| `RelayEndpointFailing` | an endpoint's circuit breaker has been open for 15 minutes | [endpoint-failing.md](docs/runbooks/endpoint-failing.md) |
| `RelayTargetDown` | Prometheus cannot reach an API, worker, or collector target for 2 minutes | [queue-lag.md](docs/runbooks/queue-lag.md) |
| `RelayCollectorDown` | Queue metrics collector fails snapshot queries (`relay_collector_up == 0`) for 2 minutes | [queue-lag.md](docs/runbooks/queue-lag.md) |
| `RelayCollectorScrapeErrors` | Collector records failed snapshot refreshes over 10 minutes | [queue-lag.md](docs/runbooks/queue-lag.md) |
| `RelayEndpointsAutoDisabledSpike` | 5 or more endpoints auto-disable within 15 minutes | [endpoint-failing.md](docs/runbooks/endpoint-failing.md) |
| `RelayLeaseRecoverySpike` | Expired worker leases are recovered frequently over 5 minutes | [queue-lag.md](docs/runbooks/queue-lag.md) |

## Load test

After hardening (PostgreSQL 16 + Redis 7 via [tests/load/benchmark.py](tests/load/benchmark.py)): **515.3 events/s** cached single ingest (`p95 73.42 ms`, 25% fewer SQL queries/request), **1,453.7 events/s** on `POST /v1/events/batch` (batch 50), **266–385 deliveries/s** (`6.15` SQL queries/delivery, **66.7 req/TCP connection**), and **18/40** (`45%`) quiet-tenant share in Wave 1 behind a 300-event noisy burst (`0.39 s` quiet drain vs `1.368 s` total). Full baseline vs hardened comparison and k6 scripts are in [docs/load-test.md](docs/load-test.md).

## Security

- **SSRF & IP-pinned pooling.** Endpoint URLs must be http(s) with no embedded credentials. Every resolved address is checked against private, loopback, link-local (including cloud metadata `169.254.169.254`), multicast, and reserved ranges; `_PinnedPoolingTransport` keys connections by `(scheme, host, port, vetted_ip)`, keeps TLS SNI/hostname validation strict, never follows redirects, and fails over cleanly across remaining vetted IPs. ([ssrf.py](relay/domain/ssrf.py), [sender.py](relay/worker/sender.py))
- **Signing & Custom Headers.** Standard Webhooks HMAC-SHA256 with secret rotation overlap, optional raw payload delivery, and reserved/unsafe custom header blocking. ([signing.py](relay/domain/signing.py), [headers.py](relay/domain/headers.py))
- **Key Ring Encryption at Rest.** Endpoint secrets and TOTP seeds support versioned AES-256-GCM key rings (`v2:<key_id>:...`) alongside backwards-compatible `v1:` decryption and resumable `python -m relay.services.reencrypt` rotation. ([crypto.py](relay/core/crypto.py), [reencrypt.py](relay/services/reencrypt.py))
- **Auth, MFA & Scoped API Keys.** Immediate JWT access revocation (`jti`/family/`token_version`), email verification, password reset, RFC 6238 TOTP MFA + recovery codes, API-key expiry/scopes/rate-limits/CIDR allowlists, CIDR-scoped proxy header trust, and strict CORS `allowed_origins`. ([auth.py](relay/services/auth.py), [totp.py](relay/core/totp.py), [middleware.py](relay/core/middleware.py))
- **Tenancy, Audit & Secret Scanning.** Strict org isolation, role checks, paginated/exportable `GET /v1/audit-logs`, soft-deleted endpoint history retention, and gitleaks scanning over Git history in CI.
- **Deployments, Edge Headers & Email.** Advisory-locked migrations (`python -m relay.db.migrate`), split API/worker/collector deployment, metrics hardening, and CSP/HSTS/nosniff headers live in [deployment-and-migrations.md](docs/runbooks/deployment-and-migrations.md); SMTP, SPF, DKIM, and DMARC setup are documented in [email-and-deliverability.md](docs/runbooks/email-and-deliverability.md).

## Project layout

```
relay/
  api/       HTTP routes (auth, organisations, API keys, endpoints, events, deliveries, health)
  core/      settings, logging, errors, security, encryption, middleware
  db/        models, migrations, engine and sessions
  domain/    pure business logic, with no web, database or network imports
  services/  use cases that combine domain logic with I/O
  worker/    claim (SKIP LOCKED), send (IP-pinned), record, and the worker loop
frontend/    the React dashboard (TypeScript, Vite, TanStack Query, Tailwind)
tests/
  unit/         fast tests, no services needed
  integration/  tests against real Postgres and Redis
  load/         the k6 load test
docs/decisions/ architecture decision records
docs/runbooks/  what to do when an alert fires
infra/observability/  Prometheus config, alert rules, Grafana dashboard
```

## Licence

[MIT](LICENSE)
