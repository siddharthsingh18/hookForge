#!/bin/bash
# Render web service: optionally seed demo data, then run API workers behind Caddy.
# Migrations run once in Render's preDeployCommand and workers run in a separate
# independently scalable service (relay-worker).
set -eu
if [ "${RELAY_DEMO_MODE:-false}" = "true" ]; then
    python -m relay.seed || echo "seed: skipped (already seeded?)" >&2
fi
export RELAY_API_HOST="${RELAY_API_HOST:-127.0.0.1}"
export RELAY_API_PORT="${RELAY_API_PORT:-8001}"
python -m relay.api &
caddy run --config /etc/caddy/Caddyfile --adapter caddyfile &
wait -n
exit 1
