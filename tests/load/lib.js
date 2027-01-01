import { sleep } from "k6";
import http from "k6/http";
import { Counter } from "k6/metrics";

const JSON_HEADERS = { "Content-Type": "application/json" };

export function normalizeBaseUrl(raw) {
  return String(raw || "http://localhost:8000").replace(/\/+$/, "");
}

export function buildOptions(metricName) {
  const rate = Number(__ENV.RATE || 0);
  const vus = Number(__ENV.VUS || (metricName === "batch_ingest" ? 20 : 50));
  const duration = __ENV.DURATION || "30s";
  const p95Ms = Number(__ENV.P95_THRESHOLD_MS || 500);
  const maxErrRate = Number(__ENV.ERROR_RATE_THRESHOLD || 0.01);

  const scenario =
    rate > 0
      ? {
          executor: "constant-arrival-rate",
          rate,
          timeUnit: __ENV.TIME_UNIT || "1s",
          duration,
          preAllocatedVUs: vus,
          maxVUs: Number(__ENV.MAX_VUS || Math.max(vus * 2, 50)),
        }
      : { executor: "constant-vus", vus, duration };

  return {
    insecureSkipTLSVerify: __ENV.INSECURE_SKIP_TLS_VERIFY === "true",
    scenarios: {
      [metricName]: scenario,
    },
    thresholds: {
      http_req_failed: [`rate<${maxErrRate}`],
      [`http_req_duration{name:${metricName}}`]: [`p(95)<${p95Ms}`],
    },
    summaryTrendStats: ["avg", "med", "p(95)", "p(99)", "max"],
  };
}

export const rateLimitedResponses = new Counter("http_429_rate_limited");
export const batchPartialFailures = new Counter("batch_items_failed");
export const batchItemsReplayed = new Counter("batch_items_replayed");

function requestJson(method, url, body, headers) {
  const res = http.request(method, url, body ? JSON.stringify(body) : null, {
    headers: Object.assign({}, JSON_HEADERS, headers || {}),
  });
  if (res.status >= 300) {
    throw new Error(`${method} ${url} -> ${res.status}: ${res.body}`);
  }
  return res;
}

function sessionHeadersFromResponse(res, orgId) {
  const headers = {};
  const cookie = Object.keys(res.cookies || {})
    .map((name) => `${name}=${res.cookies[name][0].value}`)
    .join("; ");
  if (cookie) {
    headers.Cookie = cookie;
  } else {
    const token = res.json("access_token");
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
  }
  if (orgId) {
    headers["X-Org-ID"] = orgId;
  }
  return headers;
}

function scrapeMetricValue(url, metricPrefix) {
  if (!url) return null;
  const headers = {};
  if (__ENV.METRICS_BEARER_TOKEN) {
    headers.Authorization = `Bearer ${__ENV.METRICS_BEARER_TOKEN}`;
  }
  const res = http.get(url, { headers, timeout: "5s" });
  if (res.status !== 200) {
    return { ok: false, status: res.status, sum: null };
  }
  let sum = 0;
  let matched = false;
  for (const line of res.body.split("\n")) {
    if (!line || line.startsWith("#") || !line.startsWith(metricPrefix)) continue;
    const parts = line.trim().split(/\s+/);
    const val = Number(parts[parts.length - 1]);
    if (!Number.isNaN(val)) {
      sum += val;
      matched = true;
    }
  }
  return { ok: true, status: res.status, sum: matched ? sum : null };
}

export function checkTargetsBeforeLoad(baseUrl) {
  if (__ENV.CHECK_READYZ !== "false") {
    const ready = http.get(`${baseUrl}/readyz`, { timeout: "5s" });
    if (ready.status !== 200) {
      throw new Error(`API readiness check failed (${baseUrl}/readyz -> ${ready.status}): ${ready.body}`);
    }
    const checks = ready.json("checks") || {};
    if (checks.database !== "ok" || checks.redis !== "ok") {
      throw new Error(`Dependency check unhealthy at ${baseUrl}/readyz: ${ready.body}`);
    }
  }

  if (__ENV.RECEIVER_HEALTH_URL) {
    const rx = http.get(__ENV.RECEIVER_HEALTH_URL, { timeout: "5s" });
    if (rx.status >= 400) {
      throw new Error(`Receiver health check failed (${__ENV.RECEIVER_HEALTH_URL} -> ${rx.status})`);
    }
  }

  const workerUrls = (__ENV.WORKER_METRICS_URLS || "")
    .split(",")
    .map((u) => u.trim())
    .filter(Boolean);
  for (const url of workerUrls) {
    const probe = scrapeMetricValue(url, "relay_delivery_attempts_total");
    if (__ENV.REQUIRE_METRICS === "true" && (!probe || !probe.ok)) {
      throw new Error(`Worker metrics unreachable at ${url} (status ${probe && probe.status})`);
    }
  }
}

export function setupLoadContext(tag) {
  const baseUrl = normalizeBaseUrl(__ENV.API_URL || __ENV.BASE_URL);
  checkTargetsBeforeLoad(baseUrl);

  const collectorUrl = (__ENV.COLLECTOR_METRICS_URL || "").trim();
  const collectorBefore = scrapeMetricValue(collectorUrl, "relay_queue_depth");
  const initialQueueDepth = collectorBefore && collectorBefore.ok ? collectorBefore.sum : null;

  if (__ENV.API_KEY && !__ENV.RECEIVER_URL && !__ENV.AUTH_EMAIL) {
    return {
      baseUrl,
      apiKey: __ENV.API_KEY,
      sessionHeaders: __ENV.ORG_ID ? { "X-Org-ID": __ENV.ORG_ID } : null,
      endpointId: __ENV.ENDPOINT_ID || null,
      receiverUrl: null,
      createdEndpoint: false,
      initialQueueDepth,
    };
  }

  let sessionHeaders;
  if (__ENV.SESSION_TOKEN) {
    sessionHeaders = { Authorization: `Bearer ${__ENV.SESSION_TOKEN}` };
    if (__ENV.ORG_ID) sessionHeaders["X-Org-ID"] = __ENV.ORG_ID;
  } else if (__ENV.AUTH_EMAIL && __ENV.AUTH_PASSWORD) {
    const loginRes = requestJson("POST", `${baseUrl}/v1/auth/login`, {
      email: __ENV.AUTH_EMAIL,
      password: __ENV.AUTH_PASSWORD,
    });
    sessionHeaders = sessionHeadersFromResponse(loginRes, __ENV.ORG_ID || "");
  } else {
    const email = __ENV.AUTH_REGISTER_EMAIL || `load-${tag}-${Date.now()}@example.com`;
    const regRes = requestJson("POST", `${baseUrl}/v1/auth/register`, {
      email,
      password: __ENV.AUTH_PASSWORD || "load-test-passphrase",
      organization_name: __ENV.ORG_NAME || `Load Test (${tag})`,
    });
    sessionHeaders = sessionHeadersFromResponse(regRes, "");
  }

  const apiKey =
    __ENV.API_KEY ||
    requestJson(
      "POST",
      `${baseUrl}/v1/api-keys`,
      { name: `load-${tag}-${Date.now()}`, scopes: ["events:write"] },
      sessionHeaders,
    ).json("key");

  let endpointId = __ENV.ENDPOINT_ID || null;
  let receiverUrl = (__ENV.RECEIVER_URL || "").trim() || null;
  let createdEndpoint = false;

  if (!endpointId) {
    if (!receiverUrl) {
      receiverUrl = requestJson(
        "POST",
        `${baseUrl}/v1/receivers`,
        { name: `load receiver (${tag})` },
        sessionHeaders,
      ).json("url");
    }
    const epBody = { url: receiverUrl };
    if (__ENV.ENDPOINT_RATE_LIMIT) {
      epBody.rate_limit_per_sec = Number(__ENV.ENDPOINT_RATE_LIMIT);
    }
    endpointId = requestJson("POST", `${baseUrl}/v1/endpoints`, epBody, sessionHeaders).json("id");
    createdEndpoint = true;
  }

  return {
    baseUrl,
    apiKey,
    sessionHeaders,
    endpointId,
    receiverUrl,
    createdEndpoint,
    initialQueueDepth,
  };
}

export function buildPayload(extra, padBytes) {
  const payload = Object.assign({ currency: "INR", amount: 1999 }, extra);
  if (padBytes > 0) {
    payload.pad = "x".repeat(padBytes);
  }
  return payload;
}

export function teardownLoadContext(data) {
  const startedWait = Date.now();
  const collectorUrl = (__ENV.COLLECTOR_METRICS_URL || "").trim();
  const timeoutMs = Number(__ENV.DRAIN_TIMEOUT_SECONDS || 60) * 1000;

  if (__ENV.WAIT_FOR_DRAIN === "true") {
    while (Date.now() - startedWait < timeoutMs) {
      if (collectorUrl) {
        const snap = scrapeMetricValue(collectorUrl, "relay_queue_depth");
        if (snap && snap.ok && snap.sum === 0) break;
      } else if (data.sessionHeaders && data.endpointId) {
        const pending = http.get(
          `${data.baseUrl}/v1/deliveries?endpoint_id=${data.endpointId}&status=pending&limit=1`,
          { headers: data.sessionHeaders },
        );
        const retrying = http.get(
          `${data.baseUrl}/v1/deliveries?endpoint_id=${data.endpointId}&status=retrying&limit=1`,
          { headers: data.sessionHeaders },
        );
        if (
          pending.status === 200 &&
          retrying.status === 200 &&
          (pending.json("items") || []).length === 0 &&
          (retrying.json("items") || []).length === 0
        ) {
          break;
        }
      } else {
        break;
      }
      sleep(1);
    }
  }

  if (__ENV.CLEANUP_ENDPOINT === "true" && data.createdEndpoint && data.endpointId && data.sessionHeaders) {
    http.del(`${data.baseUrl}/v1/endpoints/${data.endpointId}`, null, { headers: data.sessionHeaders });
  }
}

export function buildSummary(metricName, data) {
  if (!__ENV.SUMMARY_JSON) {
    return {};
  }
  const reqs = (data.metrics.http_reqs && data.metrics.http_reqs.values) || {};
  const failed = (data.metrics.http_req_failed && data.metrics.http_req_failed.values) || {};
  const rateLimited =
    (data.metrics.http_429_rate_limited && data.metrics.http_429_rate_limited.values) || {};
  const acceptedMetric =
    data.metrics.batch_events_accepted || data.metrics.events_accepted || { values: {} };
  const dur =
    (data.metrics[`http_req_duration{name:${metricName}}`] &&
      data.metrics[`http_req_duration{name:${metricName}}`].values) ||
    (data.metrics.http_req_duration && data.metrics.http_req_duration.values) ||
    {};
  const report = {
    script: metricName,
    topology: {
      api_url: normalizeBaseUrl(__ENV.API_URL || __ENV.BASE_URL),
      receiver_url: __ENV.RECEIVER_URL || "(built-in /v1/receivers)",
      api_host: __ENV.HOST_API || null,
      worker_hosts: __ENV.HOST_WORKER || null,
      db_host: __ENV.HOST_DB || null,
      receiver_host: __ENV.HOST_RECEIVER || null,
    },
    accepted_events: acceptedMetric.values.count || 0,
    accepted_events_per_s: acceptedMetric.values.rate || 0,
    throughput_req_per_s: reqs.rate || 0,
    requests_total: reqs.count || 0,
    http_req_failed_rate: failed.rate || 0,
    rate_limited_responses: rateLimited.count || 0,
    p95_ms: dur["p(95)"] || 0,
    p99_ms: dur["p(99)"] || 0,
    max_ms: dur.max || 0,
  };
  return {
    stdout: `\n[${metricName}] reqs=${report.requests_total} rate=${report.throughput_req_per_s.toFixed(2)}/s p95=${report.p95_ms.toFixed(2)}ms err_rate=${(report.http_req_failed_rate * 100).toFixed(2)}%\n`,
    [__ENV.SUMMARY_JSON]: JSON.stringify(report, null, 2),
  };
}
