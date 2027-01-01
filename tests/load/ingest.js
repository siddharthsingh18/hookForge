// k6 load test: single-event ingestion (POST /v1/events) runnable against
// local Docker Compose OR separate API, worker, DB, and TLS receiver hosts.
//
// Example (separate hosts):
//   API_URL=https://api.relay.example RECEIVER_URL=https://receiver.example/hook \
//   HOST_API="c7g.large" HOST_WORKER="2x c7g.large" HOST_DB="db.r7g.large" \
//   HOST_RECEIVER="c7g.medium" k6 run tests/load/ingest.js

import { check } from "k6";
import http from "k6/http";
import { Counter } from "k6/metrics";

import {
  buildOptions,
  buildPayload,
  buildSummary,
  rateLimitedResponses,
  setupLoadContext,
  teardownLoadContext,
} from "./lib.js";

const EVENT_TYPE = __ENV.EVENT_TYPE || "order.paid";
const PAYLOAD_BYTES = Number(__ENV.PAYLOAD_BYTES || 0);
const accepted = new Counter("events_accepted");

export const options = buildOptions("ingest");

export function setup() {
  return setupLoadContext("single");
}

export default function (data) {
  const headers = {
    Authorization: `Bearer ${data.apiKey}`,
    "Content-Type": "application/json",
  };
  if (__ENV.IDEMPOTENCY_PREFIX) {
    headers["Idempotency-Key"] = `${__ENV.IDEMPOTENCY_PREFIX}-${__VU}-${__ITER}`;
  }

  const response = http.post(
    `${data.baseUrl}/v1/events`,
    JSON.stringify({
      type: EVENT_TYPE,
      payload: buildPayload({ order_id: __ITER, vu: __VU }, PAYLOAD_BYTES),
    }),
    { headers, tags: { name: "ingest" } },
  );

  if (response.status === 429) {
    rateLimitedResponses.add(1);
  }
  if (check(response, { "event accepted (201/200)": (r) => r.status === 201 || r.status === 200 })) {
    accepted.add(1);
  }
}

export function teardown(data) {
  teardownLoadContext(data);
}

export function handleSummary(data) {
  const custom = buildSummary("ingest", data);
  return Object.keys(custom).length ? custom : undefined;
}
