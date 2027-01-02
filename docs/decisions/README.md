# Decision records

> **Note:** The project was renamed from **Relay** to **hookForge**. Historical ADRs retain their original references to Relay, the `relay/` Python package, and `RELAY_*` configuration variables.

One file per significant decision, copied from [0000-template.md](0000-template.md).

| # | Decision | Status |
|---|---|---|
| 0001 | [Postgres as the queue, not Celery](0001-postgres-as-queue-not-celery.md) | accepted |
| 0002 | [At-least-once delivery, not exactly-once](0002-at-least-once-delivery-not-exactly-once.md) | accepted |
| 0003 | [No ordering guarantee between events](0003-no-ordering-guarantee-between-events.md) | accepted |
| 0004 | [Standard Webhooks signature format](0004-standard-webhooks-signature-format.md) | accepted |
| 0005 | [SSRF policy: blocked ranges, no redirects](0005-ssrf-policy-blocked-ranges-no-redirects.md) | accepted |
| 0006 | [One VM, no Kubernetes](0006-one-vm-no-kubernetes.md) | accepted (evolved in 0008) |
| 0007 | [Time-based table partitioning for events, deliveries, and attempts](0007-time-partitioning-proposal.md) | proposed |
| 0008 | [Production hardening architecture (queue fairness, auth, features & operations)](0008-production-hardening-architecture.md) | accepted |
| 0009 | [Read replica routing and failover policy](0009-read-replica-routing-proposal.md) | proposed |
| 0010 | [Billing integration architecture](0010-billing-integration-proposal.md) | proposed |
