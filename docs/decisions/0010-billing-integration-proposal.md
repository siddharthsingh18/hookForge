# 0010. Billing Integration Architecture (Self-Serve Subscriptions & Usage Quotas)

- **Status:** proposed (not implemented; design proposal only)
- **Date:** 2027-01-01

## Context

Relay already enforces tenant plan tiers (`PlanTier.FREE`, `PRO`, `ENTERPRISE` on `organizations.plan`), monthly event quotas and active endpoint limits (`PlanLimits` in `relay/domain/plans.py`), Redis quota reservations (`relay/services/usage.py`), daily usage rollups (`UsageDaily`), and per-plan data/audit retention. However, plan upgrades, downgrades, customer payment methods, and delinquent payment handling currently require manual operator updates rather than automated billing integration.

## Provider Options Considered

1. **Stripe (Billing, Checkout Sessions, Customer Portal, Webhooks — recommended for developer SaaS):**
   - **Pro:** Industry-standard self-serve checkout/portal, flexible flat + metered usage billing (`UsageDaily` synced daily or per invoice cycle), Smart Retries / configurable dunning, signed webhooks (`Stripe-Signature` HMAC + timestamp), and deterministic event IDs (`evt_...`).
   - **Con:** Merchant retains legal tax compliance responsibility unless paired with Stripe Tax or an external tax engine.
2. **Merchant of Record (Paddle / Lemon Squeezy):**
   - **Pro:** Provider collects and remits global VAT/GST/sales tax as Merchant of Record.
   - **Con:** Higher per-transaction fees, less flexible hybrid flat + high-frequency metered billing APIs, and slower payout settlement.
3. **Hybrid Enterprise Invoicing (keep manual/contract billing alongside Stripe):**
   - Self-serve `Free` <-> `Pro` runs through Stripe Checkout/Portal, while `Enterprise` annual contracts allow invoice-backed manual plan overrides with contractual custom limits.

## Proposed Design

### 1. Billing Data Model (`billing_subscriptions` + `billing_webhook_events`)

- **`billing_subscriptions`:** One row per org (`org_id PK/FK`, `provider`, `provider_customer_id`, `provider_subscription_id`, `price_id`, `plan` (`PlanTier`), `status` (`active`, `trialing`, `past_due`, `canceled`, `unpaid`), `current_period_end`, `cancel_at_period_end`, `grace_until`, `provider_event_ts`, `updated_at`).
- **`billing_webhook_events`:** `(provider, event_id PRIMARY KEY, event_type, payload_hash, received_at, processed_at)` providing strict webhook idempotency inside the same database transaction as subscription/org updates.

### 2. Plan Changes (`Free` <-> `Pro` <-> `Enterprise`)

- **Upgrades (`free -> pro`):** Triggered only after confirmed Checkout/invoice payment webhook (`invoice.paid` / `customer.subscription.updated` with `status in ('active', 'trialing')`). Inside one DB transaction: update `billing_subscriptions`, set `Organization.plan`, record `AuditLog`, enqueue confirmation via `EmailOutbox`, and commit; then immediately invalidate Relay's Redis quota/plan cache so higher monthly/endpoint quotas apply right away.
- **Downgrades (`pro -> free` or `cancel_at_period_end`):**
  - Schedule downgrade cleanly at `current_period_end` by default (zero mid-month surprise truncation).
  - Never silently delete customer webhook endpoints or dead-letter history when active endpoints exceed `plan_free_max_endpoints` (10). Existing `check_endpoint_quota` in `relay/services/usage.py` naturally blocks creating new endpoints (`429 endpoint_quota_exceeded`) until the owner removes/disables excess endpoints or re-upgrades, and `plan_free_monthly_events` + `plan_free_retention_days` apply cleanly starting on the new billing boundary (giving owners a 7-day notice before shorter retention prunes older rows).

### 3. Webhook Security, Idempotency & Ordering

- **Endpoint (`POST /v1/billing/webhooks/{provider}`, unauthenticated by session, verified by HMAC):**
  - Verify raw request bytes against the provider's webhook signing secret (`hmac.compare_digest`, 5-minute replay tolerance) before JSON decoding.
  - Execute idempotency claim: `INSERT INTO billing_webhook_events ... ON CONFLICT DO NOTHING`. Duplicate deliveries return `200 OK` without side effects.
  - Guard out-of-order events (`invoice.paid` vs `customer.subscription.updated`): compare `event.created` against `billing_subscriptions.provider_event_ts` (or fetch current authoritative subscription state directly from provider API on ambiguity before overwriting `Organization.plan`).
  - Keep webhook handlers fast (verify -> DB transaction -> Redis cache invalidation -> async `EmailOutbox`); never run slow network calls inside webhook transactions except explicit provider reconciliation when out-of-order state conflicts occur.

### 4. Failed Payments, Dunning & Grace Policy

- **Transient failure (`invoice.payment_failed`, subscription -> `past_due`):**
  - Set `billing_subscriptions.status = 'past_due'` and `grace_until = now() + 7 days`.
  - Keep production webhook delivery **uninterrupted** during the grace window so a brief card expiry never drops customer webhooks.
  - Enqueue owner notification emails (`dedup_key = invoice_id:attempt_count`) via `EmailOutbox` with a link to update payment details in the Customer Portal.
- **Exhausted dunning (`customer.subscription.deleted` / `unpaid` after grace expires):**
  - Transition `Organization.plan` to `PlanTier.FREE`, record an audit log entry (`billing.downgraded_nonpayment`), invalidate Redis plan cache, and enforce `FREE` ingestion/endpoint caps without deleting existing endpoint configurations cleanly until manual intervention or retention expiry.

## Consequences

- **Positive:** Leverages Relay's existing `PlanLimits`, Redis quota reservation, `AuditLog`, and `EmailOutbox` infrastructure cleanly with atomic webhook idempotency and zero surprise webhook outages during brief card failures.
- **Next step:** Approve provider selection (Stripe + Customer Portal for self-serve, manual contract override for Enterprise) before writing Alembic billing tables and portal routes.
