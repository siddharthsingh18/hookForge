# 0006. One VM, no Kubernetes

- **Status:** accepted (evolved in [0008](0008-production-hardening-architecture.md) to split services without Kubernetes)
- **Date:** 2027-01-01 (baseline in `da52c5c`; service split in `c7222e6`)

## Context

Relay aims to be straightforward to self-host, run locally with one command (`docker compose up --build`), and deploy cheaply onto standard PaaS or single-VM hosts without requiring cluster orchestration, service meshes, or custom operators.

Note on historical evidence: Git history begins at `da52c5c`, where `render.yaml` and `deploy/render/start.sh` already targeted a single Render free-tier web container (`plan: free`) alongside Docker Compose (`docker-compose.yml`). Specific pre-baseline comparisons against Kubernetes, Nomad, or ECS are not preserved in git history and are unknown.

## Evidence in code and git history

- **Baseline `da52c5c` (`render.yaml`, `deploy/render/start.sh`):** Ran `python -m relay.db.migrate`, `relay.seed` (in demo mode), `uvicorn --factory relay.main:create_app`, `python -m relay.worker`, and `caddy` inside a single Render container, keeping deployment cost minimal and avoiding multi-component orchestration.
- **Phase 5 evolution (`c7222e6`, `e178579`, ADR `0008`, `render.yaml`, `deploy/render/start.sh`):** Under hardening, putting API, worker, collector, and migrations inside one OS process/container created scaling bottlenecks (`PROMETHEUS_MULTIPROC_DIR` metrics conflicts, duplicated queue gauge scrapes, migrations racing on scale-out, and API restarts interrupting in-flight webhook deliveries). `c7222e6` therefore separated the Render blueprint and Compose topology into three small independently scalable processes over managed PostgreSQL + Redis—still without Kubernetes:
  1. Pre-deploy advisory-locked migrations (`python -m relay.db.migrate` via Render `preDeployCommand` and Compose `migrate` init container).
  2. `relay-api` (`deploy/render/start.sh` running Caddy + multi-worker API `python -m relay.api`).
  3. `relay-worker` (`python -m relay.worker`, horizontally scalable replicas via Compose `--scale worker=N` or Render worker scaling).
  4. `relay-collector` (`python -m relay.collector`, single `pserv` for cluster-wide queue gauges).

## Options considered

1. **Simple VM / Compose / PaaS container deployment without Kubernetes (implemented; split into API, worker, and collector services in Phase 5):** Preserves one-command local startup (`docker compose up`), low operational overhead, and starter PaaS compatibility while allowing independent API and worker scaling.
2. **Kubernetes cluster orchestration (Helm charts, HPA, Ingress controllers, external operators):** Adds cluster control-plane complexity and operational cost unjustified for Relay's current scale and repository footprint.

## Decision

Deploy Relay on straightforward container/VM hosts (Docker Compose and a three-service Render Blueprint backed by managed PostgreSQL and Redis) rather than introducing Kubernetes manifests or cluster dependencies.

## Consequences

- **Easier:** Fast onboarding (`docker compose up --build`), minimal infrastructure footprint, and simple pre-deploy migrations + independent worker scaling.
- **Harder:** Automated multi-region failover, custom pod bin-packing, or complex network policies must be handled at the cloud/PaaS layer unless deployment topology outgrows simple service blueprints.
