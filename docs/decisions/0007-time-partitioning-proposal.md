# 0007. Time-based table partitioning for events, deliveries, and attempts

- **Status:** proposed (not implemented; awaiting approval)
- **Date:** 2027-01-01

## Context

`events`, `deliveries`, and `attempts` are currently unpartitioned PostgreSQL tables. As ingestion volume grows, deleting expired rows via `DELETE` batches in `relay/services/retention.py` creates B-tree index bloat, autovacuum pressure, and write amplification across `events`, `deliveries`, and `attempts`.

PostgreSQL declarative partitioning (`PARTITION BY RANGE`) allows old data to be dropped via `ALTER TABLE ... DETACH PARTITION ... CONCURRENTLY` + `DROP TABLE` with near-zero vacuum overhead and keeps active indexes small enough to stay resident in `shared_buffers`.

However, PostgreSQL imposes strict constraints on partitioned tables that affect Relay's existing schema:
1. Every `PRIMARY KEY` and `UNIQUE` constraint on a partitioned table must include all partition key columns.
2. Foreign keys referencing a partitioned table (`deliveries.event_id -> events`, `attempts.delivery_id -> deliveries`) must reference a `PRIMARY KEY` or `UNIQUE` constraint on the target (which must include the target's partition key), and `DETACH PARTITION` is blocked if any child partition still references rows in the detached parent partition.
3. Global cross-partition uniqueness—specifically `uq_events_org_id_idempotency_key` (`(org_id, idempotency_key)`)—cannot be enforced across partitions by a partitioned unique index unless the partition key (`created_at`) is part of the constraint.

## Options considered

1. **Monthly/weekly declarative `RANGE` partitioning with composite keys + separate `event_idempotency` lookup table (recommended):**
   - Partition `events(created_at)`, `deliveries(created_at)` (inherited from `event.created_at` so parent/child partitions align!), and `attempts(started_at)` on **weekly** or **monthly** ranges (e.g., weekly for high volume, monthly for moderate volume, with automated partition pre-creation 2–4 periods ahead).
   - **Pro:** Instant partition drops; aligns `events` and `deliveries` retention boundaries cleanly; preserves strict `Idempotency-Key` uniqueness across partitions via a small unpartitioned `event_idempotency` table.
   - **Con:** Requires composite PKs `(id, created_at)` on `events` and `deliveries`, storing `event_created_at` on `deliveries` and `delivery_created_at` on `attempts` (or dropping cross-table FKs on `attempts` in favor of partition alignment + retention guard).
2. **Keep single tables + `pg_repack` / aggressive autovacuum:**
   - **Pro:** Zero schema complexity.
   - **Con:** Does not bound active index working-set size or eliminate vacuum/WAL cost of mass deletes.

## Proposed design

### 1. Partition keys and primary keys
- **`events`:** `PARTITION BY RANGE (created_at)` with `PRIMARY KEY (id, created_at)`.
  - All per-tenant queries carry `created_at` range or accept PK `(id, created_at)` (for single-event lookup by `id` alone, `events` keeps a local index `(org_id, id)` across the small number of active partitions, or partition pruning via cursor/event metadata).
- **`deliveries`:** `PARTITION BY RANGE (event_created_at)` (or `created_at` set equal to `event.created_at` at ingest) with `PRIMARY KEY (id, created_at)` and `UNIQUE (event_id, endpoint_id, created_at)`.
  - Because `Delivery.created_at` equals `Event.created_at` when created in `create_event`, an event and all of its deliveries live in the **exact same time window**, enabling partition-aligned FK:
    `FOREIGN KEY (event_id, created_at) REFERENCES events (id, created_at) ON DELETE CASCADE`.
  - Keep partial indexes `deliveries_due`, `deliveries_due_by_endpoint`, and `deliveries_expired_locks` per partition—active partitions stay tiny, and finished older partitions have near-empty partial indexes.
- **`attempts`:** `PARTITION BY RANGE (started_at)` with `PRIMARY KEY (id, started_at)`.
  - Since an attempt for an old replayed delivery can occur weeks after `delivery.created_at`, `attempts.started_at` can belong to a *newer* partition than `deliveries.created_at`.
  - Therefore either:
    - **(a)** store `delivery_created_at` on `attempts` and reference `deliveries(id, created_at) ON DELETE CASCADE` (note: detaching a `deliveries` partition requires confirming no newer `attempts` partition still holds rows for it, OR cascading delete before detach), **or**
    - **(b)** omit the DB foreign key from `attempts` to `deliveries` (keeping `org_id` FK to `organizations`, which is unpartitioned) and rely on retention ordering (only drop `deliveries` partition `P` once `P`'s retention has passed AND no unfinished deliveries exist AND `attempts` older than `P` + max replay window are dropped or orphaned rows cleaned). Option **(a)** with `delivery_created_at` preserves strict referential integrity.

### 2. Cross-partition idempotency (`Idempotency-Key`)
Because `UNIQUE (org_id, idempotency_key)` cannot span partitions in PostgreSQL without `created_at`, introduce a small unpartitioned lookup table:
- `event_idempotency (org_id uuid, idempotency_key varchar(255), event_id uuid, event_created_at timestamptz, expires_at timestamptz, PRIMARY KEY (org_id, idempotency_key))`.
- Inside `create_event` (same transaction as outbox):
  1. When `idempotency_key IS NOT NULL`, `INSERT INTO event_idempotency (...) ON CONFLICT (org_id, idempotency_key) DO NOTHING RETURNING event_id`.
  2. If conflict: look up `(event_id, event_created_at)` in `event_idempotency`, fetch the `Event` with partition-pruning `WHERE id = :event_id AND created_at = :event_created_at`, check `(type, payload)` match, and replay or raise `409`.
  3. Periodic maintenance purges rows from `event_idempotency` where `expires_at < now()` (bounded by idempotency TTL, e.g., 7–30 days), keeping this table compact.

### 3. Safe retention & partition lifecycle
- Pre-create partitions via `MaintenanceWorker` (guarded by `ScheduledJob` / advisory lock) for `current_period + 3` periods ahead, plus a `DEFAULT` safety partition so writes never fail if maintenance lags.
- Before detaching an expired partition `P` of `events` / `deliveries`:
  1. Check `NOT EXISTS (SELECT 1 FROM deliveries_P WHERE status IN ('pending', 'in_flight', 'retrying'))`.
  2. If any unfinished rows remain (e.g., an event replayed right before expiry), migrate those few rows (or postpone detach for `P` until drained).
  3. Run `ALTER TABLE ... DETACH PARTITION ... CONCURRENTLY`, then `DROP TABLE ...`.

### 4. Zero-downtime live migration & rollback plan
1. **Expand:** Create `event_idempotency` and new partitioned tables `events_p`, `deliveries_p`, `attempts_p` (with initial past + future partitions).
2. **Dual-write trigger / app write:** Install a lightweight `AFTER INSERT OR UPDATE OR DELETE` trigger (or app dual-write) from old tables to `_p` tables, plus backfill historical rows in reverse-chronological batches of 5,000 rows (`LIMIT 5000` inside autocommit transactions) and populate `event_idempotency` for active keys.
3. **Verify parity:** Run row-count and checksum verification across recent partitions; validate foreign keys and indexes on `_p`.
4. **Cutover:** Inside a brief transaction (`SET LOCAL lock_timeout = '2s'`), acquire `ACCESS EXCLUSIVE` on the three tables, drain any remaining delta, swap names (`ALTER TABLE events RENAME TO events_old; ALTER TABLE events_p RENAME TO events; ...`), and drop dual-write triggers.
5. **Rollback:** Keep `events_old`, `deliveries_old`, `attempts_old` read-only (or reverse-synced via trigger for a short bake window) so renaming back reverses the cutover cleanly.

## Measurable Trigger Thresholds (When to Implement)

Do **not** pay the schema/operational complexity of declarative partitioning while single tables fit comfortably in memory and autovacuum keeps up. Implement ADR 0007 only when any **two** operational thresholds (or any single hard saturation threshold) are observed consistently over 7 days:

| Signal | Where to measure | Trigger threshold |
|---|---|---|
| **Combined hot table + index size** | `pg_total_relation_size('events') + pg_total_relation_size('deliveries') + pg_total_relation_size('attempts')` | Exceeds **`50 GB`** or **`2×` PostgreSQL `shared_buffers`** (index working set spills heavily to disk) |
| **Retention batch `DELETE` duration** | `MaintenanceWorker` structured logs / DB statement duration (`relay/services/retention.py`) | Daily batched `DELETE` loop runs **`> 30 min/day`** or falls behind daily ingest churn (`rows inserted/day > rows deleted/day`) |
| **Autovacuum / dead-tuple bloat** | `pg_stat_user_tables` (`n_dead_tup / n_live_tup`) & `pgstattuple` on `deliveries` / `attempts` | Dead tuples consistently **`> 25–30%`** or partial queue index (`deliveries_due`) bloat degrades sequential/index scan efficiency |
| **Worker claim latency** | Worker `claim_due` query timing / `pg_stat_statements` | `p95` `claim_due` execution exceeds **`25 ms`** under normal load despite up-to-date `ANALYZE` statistics |
| **Retention IOPS / WAL pressure** | Cloud DB IOPS & WAL generation metrics during maintenance window | Retention deletes consume **`> 35–40%`** of provisioned storage IOPS or cause measurable ingest/delivery `p95` spikes |

## Consequences

- **Easier:** Retention drops old weeks/months in milliseconds with zero table bloat; active queue/explorer indexes stay small.
- **Harder:** Queries fetching an `Event` or `Delivery` solely by `id` without `created_at` scan all active partitions (bounded to ~4–5 partitions for 30-day weekly retention); `Replay` of very old events across partition boundaries requires updating or moving rows carefully.
- **Next step:** Review and approve before implementing migration and `event_idempotency` table.
