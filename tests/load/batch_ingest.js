// k6 load test: bulk ingestion via POST /v1/events/batch runnable against
// local Docker Compose OR separate API, worker, DB, and TLS receiver hosts.
//
// Example (separate hosts):
//   API_URL=https://api.relay.example RECEIVER_URL=https://receiver.example/hook \
//   BATCH_SIZE=50 VUS=20 DURATION=30s k6 run tests/load/batch_ingest.js

import { check } from "k6";
import http from "k6/http";
import { Counter } from "k6/metrics";

import {
  batchItemsReplayed,
  batchPartialFailures,
  buildOptions,
  buildPayload,
  buildSummary,
  rateLimitedResponses,
  setupLoadContext,
  teardownLoadContext,
} from "./lib.js";

const BATCH_SIZE = Number(__ENV.BATCH_SIZE || 50);
const EVENT_TYPE = __ENV.EVENT_TYPE || "order.paid";
const PAYLOAD_BYTES = Number(__ENV.PAYLOAD_BYTES || 0);
const eventsAccepted = new Counter("batch_events_accepted");

export const options = buildOptions("batch_ingest");

export function setup() {
  return setupLoadContext("batch");
}

export default function (data) {
  const items = [];
  for (let i = 0; i < BATCH_SIZE; i += 1) {
    const item = {
      type: EVENT_TYPE,
      payload: buildPayload({ order_id: `${__VU}-${__ITER}-${i}` }, PAYLOAD_BYTES),
    };
    if (__ENV.IDEMPOTENCY_PREFIX) {
      item.idempotency_key = `${__ENV.IDEMPOTENCY_PREFIX}-${__VU}-${__ITER}-${i}`;
    }
    items.push(item);
  }

  const response = http.post(
    `${data.baseUrl}/v1/events/batch`,
    JSON.stringify({ items }),
    {
      headers: {
        Authorization: `Bearer ${data.apiKey}`,
        "Content-Type": "application/json",
      },
      tags: { name: "batch_ingest" },
    },
  );

  if (response.status === 429) {
    rateLimitedResponses.add(1);
  }
  const ok = check(response, {
    "batch status 200": (r) => r.status === 200,
    "zero failed batch items": (r) => {
      if (r.status !== 200) return false;
      const body = r.json();
      return body && body.failed === 0;
    },
  });
  if (response.status === 200) {
    const body = response.json();
    if (body) {
      eventsAccepted.add(body.created || 0);
      if (body.replayed) batchItemsReplayed.add(body.replayed);
      if (body.failed) batchPartialFailures.add(body.failed);
    }
  } else if (ok) {
    eventsAccepted.add(BATCH_SIZE);
  }
}

export function teardown(data) {
  teardownLoadContext(data);
}

export function handleSummary(data) {
  const custom = buildSummary("batch_ingest", data);
  return Object.keys(custom).length ? custom : undefined;
}
