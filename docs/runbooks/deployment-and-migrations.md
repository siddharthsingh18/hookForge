# Runbook: Deployment, Migrations, and Rollback

This runbook documents production rollout, pre-deploy migrations (guarded by a PostgreSQL session advisory lock), key rotation, and safe rollback procedures.

## Migrations executed (`0007` – `0010`)

| Migration | Scope | Online-safety strategy | Reversible |
|---|---|---|---|
| `0007_phase1_total_attempts` | `deliveries.total_attempts` | Nullable add, batched 5,000-row backfill, `DEFAULT 0`, `NOT NULL` | Yes (`drop_column`) |
| `0008_phase2_indexes` | `attempts.org_id`, `(org_id, status)`, time/expiry indexes | Nullable add, batched join backfill, `SET NOT NULL`, `CREATE INDEX CONCURRENTLY` (`autocommit_block`) | Yes (concurrent index + column drop) |
| `0009_phase3_auth_and_api_key_controls` | Key-ring auth metadata, revocation/reset/verification/MFA tables, scoped API-key columns & `CHECK` constraints | Safe column/table adds, `ADD CONSTRAINT ... NOT VALID` + `VALIDATE CONSTRAINT`, `CREATE INDEX CONCURRENTLY` | Yes (drops constraints, indexes, columns, tables) |
| `0010_phase4_product_features` | `organizations.plan`, `endpoints` custom headers/auto-disable/`deleted_at`, partial active index, `events` `raw_payload`/`deliver_at`, `email_outbox`, `usage_daily` | Nullable/default columns, partial `CREATE INDEX CONCURRENTLY`, `NOT VALID` + `VALIDATE CONSTRAINT` | Yes (drops constraints, indexes, columns, tables) |

## Pre-deploy migration & rollout sequence

1. **Pre-flight backup / verification:** Ensure PostgreSQL PITR/snapshot exists and verify replication lag is healthy.
2. **Run migrations once as a pre-deploy step:**
   ```bash
   python -m relay.db.migrate upgrade head
   ```
   `relay.db.migrate` acquires a session-level PostgreSQL advisory lock (`MIGRATION_LOCK_KEY = 0x52454C4159000001`), serializing concurrent deploy hooks cleanly even across `autocommit_block()` `CREATE INDEX CONCURRENTLY` steps.
3. **Roll out split services cleanly:**
   - **API (`python -m relay.api` / `relay-api`):** Start with `PROMETHEUS_MULTIPROC_DIR` set and `RELAY_METRICS_INCLUDE_QUEUE_GAUGES=false` when deploying with multiple API workers (`RELAY_API_WORKERS > 1`).
   - **Workers (`python -m relay.worker` / `relay-worker`):** Scale independently (`docker compose up -d --scale worker=N`); gracefully finishes in-flight HTTP attempts inside `stop_grace_period: 30s` and flushes Redis usage buffers before exiting.
   - **Queue collector (`python -m relay.collector` / `relay-collector`):** Run **one** collector instance on port `9101` for cluster-wide queue depth, oldest overdue age, and open breaker gauges.
4. **Metrics endpoint protection (`RELAY_METRICS_AUTH_TOKEN`, `RELAY_METRICS_ALLOW_CIDRS`):**
   - In `RELAY_ENVIRONMENT=production`, `/docs`, `/redoc`, and `/openapi.json` are disabled (`404`) by default, and `/metrics` **fails closed** across the API (`:8000`), collector (`:9101`), and worker (`:9100`) servers:
     - `RELAY_METRICS_PUBLIC=true` and catch-all `/0` networks in `RELAY_METRICS_ALLOW_CIDRS` are rejected at startup.
     - If neither `RELAY_METRICS_AUTH_TOKEN` nor `RELAY_METRICS_ALLOW_CIDRS` is set, `/metrics` returns `404 Not Found`.
     - If only `RELAY_METRICS_ALLOW_CIDRS` is set, only direct peers (or `RELAY_TRUSTED_PROXY_CIDRS`-verified forwarded client IPs) inside those networks are permitted (`404` otherwise).
     - If `RELAY_METRICS_AUTH_TOKEN` (minimum 16 characters in production; blank values rejected) is set, scrapes require `Authorization: Bearer <RELAY_METRICS_AUTH_TOKEN>` (`401` otherwise).
     - If **both** are configured, callers must match the CIDR allowlist **and** supply the bearer token.
   - Example Prometheus scrape target configuration (placeholders only):
     ```yaml
     - job_name: relay-api
       authorization:
         type: Bearer
         credentials_file: /etc/prometheus/secrets/relay_metrics_token
       static_configs:
         - targets: ["api.internal.example:8000"]
     ```
5. **Edge security headers & CSP rollout (`deploy/render/Caddyfile`, `frontend/Caddyfile`):**
   - Both edge proxies set `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: strict-origin-when-cross-origin` (`deploy/render/Caddyfile` also sets `Strict-Transport-Security: max-age=31536000; includeSubDomains`).
   - `Content-Security-Policy-Report-Only` is configured strictly without `'unsafe-inline'` (`default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`). React `style={{...}}` DOM updates stay allowed under `style-src 'self'`, and Chromium E2E ([csp-headers.spec.ts](../../frontend/e2e/csp-headers.spec.ts)) verified **0 violations** across all routes in both Report-Only and enforced mode before final promotion.
   - **Enforcing CSP:** Once approved after reviewing staging/E2E violation results, rename `Content-Security-Policy-Report-Only` to `Content-Security-Policy` in both Caddyfiles.
6. **Alertmanager routing & inhibition (`infra/observability/alertmanager/alertmanager.yml`):**
   - Local Compose runs `prom/alertmanager:v0.28.1` (`:9093`), receiving alerts from Prometheus with grouping by `(alertname, severity, job)`, severity routing (`severity="page"` -> `pager-oncall`, `severity="notify"` -> `team-ops-chat`, fallback -> `default-notifications`), and inhibition rules so `RelayTargetDown` and `RelayCollectorDown` suppress downstream `RelayCollectorScrapeErrors` noise. Replace the `*.example.invalid` placeholder webhooks with encrypted secret URLs outside Git.
7. **Encryption key rotation (optional zero-downtime rollout):**
   - Step A: Deploy new key ring in `RELAY_ENCRYPTION_KEYS` keeping existing primary ID, or deploy readers first with old primary + new decrypt keys.
   - Step B: Switch `RELAY_ENCRYPTION_PRIMARY_KEY_ID` to the new key ID.
   - Step C: Re-encrypt existing `endpoint_secrets` and `users.mfa_secret_encrypted` in resumable keyset batches:
     ```bash
     python -m relay.services.reencrypt --batch-size 500
     ```
   - Step D: Retire the old key ID only after `--dry-run` confirms zero `v1`/old-`v2` ciphertexts remain.

## Rollback steps

1. **Stop new application rollout first** (roll back API/worker container tags to the previous healthy release). Schema migrations `0007`–`0010` are additive (`NULL`/defaulted columns & new tables) so existing code paths continue functioning during code rollback.
2. **If a schema rollback is required** after downgrading application instances:
   ```bash
   python -m relay.db.migrate downgrade <target_revision>
   ```
   - Rolling back `0010` removes `usage_daily`, `email_outbox`, `raw_payload`, `deliver_at`, soft-delete/auto-disable columns, and `plan`.
   - Rolling back `0009` removes Phase 3 auth/MFA/revocation tables and API-key scope/allowlist columns.
   - **Note on Phase 3 encryption rollback:** Keep old keys inside `RELAY_ENCRYPTION_KEYS` until any `v2:` ciphertexts created on the newer release are re-encrypted or no longer needed before stripping key-ring support.
