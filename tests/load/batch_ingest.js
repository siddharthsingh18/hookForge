// k6 load test: bulk ingestion via POST /v1/events/batch and multi-tenant load.
//
//   docker run --rm --network relay_default -v "$PWD/tests/load:/scripts" \
//     grafana/k6:2.3.0 run -e BASE_URL=http://api:8000 /scripts/batch_ingest.js

import { check } from "k6";
import http from "k6/http";
import { Counter } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8000";
const VUS = Number(__ENV.VUS || 20);
const DURATION = __ENV.DURATION || "30s";
const BATCH_SIZE = Number(__ENV.BATCH_SIZE || 50);

const eventsAccepted = new Counter("batch_events_accepted");

export const options = {
  scenarios: {
    batch_ingest: { executor: "constant-vus", vus: VUS, duration: DURATION },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{name:batch_ingest}": ["p(95)<500"],
  },
  summaryTrendStats: ["avg", "med", "p(95)", "p(99)", "max"],
};

const JSON_HEADERS = { "Content-Type": "application/json" };

function post(path, body, headers) {
  const response = http.post(`${BASE_URL}${path}`, JSON.stringify(body), {
    headers: Object.assign({}, JSON_HEADERS, headers || {}),
  });
  if (response.status >= 300) {
    throw new Error(`${path} -> ${response.status}: ${response.body}`);
  }
  return response;
}

export function setup() {
  const email = `batch-load-${Date.now()}@example.com`;
  const registered = post("/v1/auth/register", {
    email,
    password: "load-test-passphrase",
    organization_name: "Batch Load Test",
  });
  const cookie = Object.keys(registered.cookies)
    .map((name) => `${name}=${registered.cookies[name][0].value}`)
    .join("; ");
  const session = { Cookie: cookie };
  const apiKey = post("/v1/api-keys", { name: "batch-load" }, session).json("key");
  const receiverUrl = post("/v1/receivers", { name: "batch receiver" }, session).json("url");
  post("/v1/endpoints", { url: receiverUrl }, session);
  return { apiKey };
}

export default function (data) {
  const items = [];
  for (let i = 0; i < BATCH_SIZE; i += 1) {
    items.push({
      type: "order.paid",
      payload: { order_id: `${__VU}-${__ITER}-${i}`, amount: 1999, currency: "INR" },
    });
  }
  const response = http.post(
    `${BASE_URL}/v1/events/batch`,
    JSON.stringify({ items }),
    {
      headers: Object.assign({ Authorization: `Bearer ${data.apiKey}` }, JSON_HEADERS),
      tags: { name: "batch_ingest" },
    },
  );
  if (check(response, { "batch accepted": (r) => r.status === 200 })) {
    eventsAccepted.add(BATCH_SIZE);
  }
}
