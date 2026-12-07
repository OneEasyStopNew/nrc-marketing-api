// Load test for the marketing API (NRC-26): read endpoints, request validation and access
// boundaries. k6 (https://k6.io), run from a laptop or a pod that can reach the API; nothing to
// install in the app.
//
// It never creates anything: no creative, validation run or generation job, so it spends no
// provider credits and needs no Bedrock or Higgsfield quota. The 422 checks send invalid bodies,
// which FastAPI rejects before any handler or database write runs.
//
//   k6 run deploy/loadtest/api-read.js \
//     -e BASE_URL=https://<internal API host> -e TOKEN=<access token of a test creator> \
//     -e TENANT_ID=<their tenant> -e CREATIVE_ID=<a creative in it> \
//     -e OTHER_TENANT_ID=<a tenant they are not in> -e OTHER_CREATIVE_ID=<a creative there> \
//     -e PROFILE=smoke            # smoke: 1 req/s for 1 min; load: ramp to RATE, hold 10 min
//     -e RATE=20                  # load profile, iterations per second (each is 1 request)
//
// TOKEN: an access token from the hosted login (code + PKCE) for one of the staging test users;
// it lasts an hour, so keep runs under that. Never commit it or put it in a shell history file.
// OTHER_* are optional; without them the cross-tenant checks are skipped.
//
// RATE is capped at MAX_RATE: each API pod holds DB_POOL_SIZE + DB_MAX_OVERFLOW connections, and
// docs/capacity.md has the budget. Raise the cap only after reading it, and tell whoever else
// uses staging before a load run.

import http from "k6/http";
import { check } from "k6";

const MAX_RATE = 50;
const PREFIX = "/v1/marketing";

const BASE_URL = (__ENV.BASE_URL || "").replace(/\/$/, "");
const TOKEN = __ENV.TOKEN || "";
const TENANT_ID = __ENV.TENANT_ID || "";
const CREATIVE_ID = __ENV.CREATIVE_ID || "";
const OTHER_TENANT_ID = __ENV.OTHER_TENANT_ID || "";
const OTHER_CREATIVE_ID = __ENV.OTHER_CREATIVE_ID || "";
const PROFILE = __ENV.PROFILE || "smoke";
const RATE = Number(__ENV.RATE || "20");

function refuse(message) {
  throw new Error(`refused: ${message}`);
}

if (!BASE_URL) refuse("set BASE_URL");
const local = /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(BASE_URL);
if (!local && !BASE_URL.startsWith("https://")) refuse("BASE_URL must be https (or localhost)");
if (!TOKEN || !TENANT_ID || !CREATIVE_ID) refuse("set TOKEN, TENANT_ID and CREATIVE_ID");
if (!["smoke", "load"].includes(PROFILE)) refuse("PROFILE is smoke or load");
if (!(RATE > 0 && RATE <= MAX_RATE)) refuse(`RATE must be between 1 and ${MAX_RATE}`);

const scenarios = {
  smoke: {
    executor: "constant-arrival-rate",
    rate: 1,
    timeUnit: "1s",
    duration: "1m",
    preAllocatedVUs: 2,
    maxVUs: 5,
  },
  load: {
    executor: "ramping-arrival-rate",
    startRate: 1,
    timeUnit: "1s",
    preAllocatedVUs: Math.ceil(RATE / 2),
    maxVUs: RATE * 2,
    stages: [
      { target: RATE, duration: "2m" },
      { target: RATE, duration: "10m" },
      { target: 0, duration: "1m" },
    ],
  },
};

export const options = {
  scenarios: { api: scenarios[PROFILE] },
  // Expected 4xx (the validation and boundary checks) are not failures: each request declares
  // its expected status below.
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{kind:read}": ["p(95)<500", "p(99)<1500"],
    "http_req_duration{kind:reject}": ["p(95)<300"],
    checks: ["rate>0.99"],
  },
};
// Don't run with --http-debug=full against staging: it prints the Authorization header.

function headers(tenant) {
  const h = { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" };
  if (tenant) h["X-Tenant-Id"] = tenant;
  return h;
}

function get(name, path, expected, tenant = TENANT_ID, auth = true) {
  const params = {
    headers: auth ? headers(tenant) : {},
    tags: { name, kind: expected < 400 ? "read" : "reject" },
    responseCallback: http.expectedStatuses(expected),
  };
  const response = http.get(`${BASE_URL}${PREFIX}${path}`, params);
  check(response, { [`${name} is ${expected}`]: (r) => r.status === expected });
}

function postInvalid(name, path) {
  const params = {
    headers: { ...headers(TENANT_ID), "Idempotency-Key": `loadtest-${__VU}-${__ITER}` },
    tags: { name, kind: "reject" },
    responseCallback: http.expectedStatuses(422),
  };
  // Missing every required field: rejected by validation, nothing is written.
  const response = http.post(`${BASE_URL}${PREFIX}${path}`, "{}", params);
  check(response, { [`${name} is 422`]: (r) => r.status === 422 });
}

// Weighted towards what the web app calls most: one request per iteration.
const requests = [
  [6, () => get("GET /me", "/me", 200, null)],
  [6, () => get("GET /context", "/context", 200)],
  [8, () => get("GET /media", "/media?limit=20", 200)],
  [8, () => get("GET /creatives/{id}", `/creatives/${CREATIVE_ID}`, 200)],
  [4, () => get("GET /creatives/{id}/versions", `/creatives/${CREATIVE_ID}/versions`, 200)],
  [3, () => get("GET /policies/active", "/policies/active", 200)],
  [3, () => get("GET /assets/upload-limits", "/assets/upload-limits", 200)],
  [2, () => postInvalid("POST /creatives invalid", "/creatives")],
  [2, () => postInvalid("POST /creative-jobs invalid", "/creative-jobs")],
  [1, () => get("GET /me without token", "/me", 401, null, false)],
];
if (OTHER_TENANT_ID) {
  // A tenant the user doesn't belong to: 403, whatever the creative id.
  requests.push([1, () => get("GET other tenant", `/creatives/${CREATIVE_ID}`, 403, OTHER_TENANT_ID)]);
}
if (OTHER_CREATIVE_ID) {
  // Another tenant's creative under the user's own tenant: row-level security hides it.
  requests.push([1, () => get("GET other tenant's creative", `/creatives/${OTHER_CREATIVE_ID}`, 404)]);
}

const totalWeight = requests.reduce((sum, [weight]) => sum + weight, 0);

export default function () {
  let pick = Math.random() * totalWeight;
  for (const [weight, run] of requests) {
    pick -= weight;
    if (pick < 0) {
      run();
      return;
    }
  }
}
