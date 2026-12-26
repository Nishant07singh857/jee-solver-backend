// JEE Solver — k6 load test (QA review, 2026-12-23)
//
// ⚠️  CHETAABNI / WARNING — PAID API:
//   The AI scenario below calls a REAL Nemotron/Groq-backed route
//   (POST /api/v1/questions/chat). Every request costs real money /
//   quota on whichever API key the target backend is configured
//   with, and it also burns the test user's LLM rate-limit budget
//   (default 20 units / 10 min / user — see app/core/rate_limit.py).
//   It is therefore DISABLED by default. Only enable it
//   (INCLUDE_AI=1) against a LOCAL or staging backend whose AI keys
//   are mock/test keys, or when you deliberately accept the bill.
//   NEVER point INCLUDE_AI=1 at production with a paid key.
//
// What this covers (the read-heavy paths a launch spike hits first):
//   1. GET  /api/v1/health                  (public liveness)
//   2. GET  /api/v1/questions/topics        (auth, read bucket)
//   3. GET  /api/v1/users/leaderboard       (auth, read bucket 300/min/user)
//   4. POST /api/v1/questions/chat          (auth, LLM bucket) — opt-in only
//
// Auth: topics/leaderboard/chat require a Firebase ID token. Pass a
// THROWAWAY test account's token via env — never a real user's, and
// never commit it:
//   BASE_URL=http://localhost:8000 ID_TOKEN=<test-token> k6 run scripts/loadtest.js
// Without ID_TOKEN only the health scenario runs (the rest skip with
// a console warning), so the script is safe to smoke-run anywhere.
//
// Rate-limit reality check: leaderboard is limited per USER
// (300/min), chat per user (20/10min). A single token therefore
// measures "one abusive user", not "1000 distinct users". For a
// true multi-user test, rotate tokens: ID_TOKENS=tok1,tok2,... and
// each VU picks one. 429s are counted separately (rate_limited
// metric) instead of failing the run — a 429 from the limiter is
// the system working as designed, not an error.
//
// Thresholds are launch-gate suggestions, not measured baselines
// (k6 was not available in the review environment; first real run
// should record actuals and then tighten/loosen deliberately).

import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate } from 'k6/metrics';

const BASE_URL = (__ENV.BASE_URL || 'http://localhost:8000').replace(/\/+$/, '');
// Production guard: load-testing a non-local target needs an
// explicit ALLOW_REMOTE_TARGET=1 acknowledgement.
if (!/^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(BASE_URL)
    && __ENV.ALLOW_REMOTE_TARGET !== '1') {
  throw new Error(
    'Refusing non-local BASE_URL without ALLOW_REMOTE_TARGET=1: ' + BASE_URL
  );
}
const INCLUDE_AI = __ENV.INCLUDE_AI === '1';
const TOKENS = (__ENV.ID_TOKENS || __ENV.ID_TOKEN || '')
  .split(',')
  .map((t) => t.trim())
  .filter(Boolean);

const rateLimited = new Counter('rate_limited_responses');
const serverErrors = new Rate('server_error_rate');

export const options = {
  scenarios: {
    // Liveness must stay fast even while everything else burns:
    // it touches no external service (main.py health_check).
    health: {
      executor: 'constant-arrival-rate',
      rate: 50, // 50 req/s sustained
      timeUnit: '1s',
      duration: '2m',
      preAllocatedVUs: 20,
      maxVUs: 100,
      exec: 'healthScenario',
      tags: { scenario: 'health' },
    },
    // Ramp to ~1000 users arriving inside a minute, then hold.
    // ramping-vus models distinct browsers; pair with ID_TOKENS
    // rotation for distinct rate-limit buckets.
    topics_and_leaderboard: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '1m', target: 200 },
        { duration: '1m', target: 1000 },
        { duration: '2m', target: 1000 },
        { duration: '30s', target: 0 },
      ],
      exec: 'readScenario',
      tags: { scenario: 'reads' },
    },
    // Opt-in only (see warning at top). Tiny on purpose: this is a
    // latency probe of the AI path, not a quota bonfire. 1 req/5s
    // for 1 minute = 12 paid calls worst case.
    ...(INCLUDE_AI
      ? {
          ai_chat_probe: {
            executor: 'constant-arrival-rate',
            rate: 1,
            timeUnit: '5s',
            duration: '1m',
            preAllocatedVUs: 2,
            maxVUs: 5,
            exec: 'aiScenario',
            tags: { scenario: 'ai' },
          },
        }
      : {}),
  },
  thresholds: {
    // Health: p95 < 200ms, essentially never fails.
    'http_req_duration{scenario:health}': ['p(95)<200', 'p(99)<500'],
    'http_req_failed{scenario:health}': ['rate<0.001'],
    // Reads at 1000 VUs: p95 < 800ms is the launch bar; 429s from
    // the per-user limiter are excluded from http_req_failed via
    // the custom handling below only if tokens rotate — with one
    // token expect failures once 300/min/user is exhausted.
    'http_req_duration{scenario:reads}': ['p(95)<800', 'p(99)<2000'],
    // AI path is provider-bound (backend timeout 60s): p95 < 15s
    // is a sanity bar, not a promise. Only evaluated when enabled.
    ...(INCLUDE_AI
      ? { 'http_req_duration{scenario:ai}': ['p(95)<15000'] }
      : {}),
    // 5xx anywhere must stay under 1% — the real failure signal.
    server_error_rate: ['rate<0.01'],
    checks: ['rate>0.99'],
  },
};

function pickToken() {
  if (TOKENS.length === 0) return null;
  // Deterministic per-VU token so one VU = one user bucket.
  return TOKENS[(__VU - 1) % TOKENS.length];
}

function authHeaders() {
  const token = pickToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

function record(res) {
  if (res.status === 429) rateLimited.add(1);
  serverErrors.add(res.status >= 500);
  return res;
}

export function healthScenario() {
  const res = record(http.get(`${BASE_URL}/api/v1/health`, {
    tags: { name: 'GET /api/v1/health' },
  }));
  check(res, {
    'health 200': (r) => r.status === 200,
    'health status ok': (r) => {
      try { return r.json('status') === 'ok'; } catch (e) { return false; }
    },
  });
}

export function readScenario() {
  if (TOKENS.length === 0) {
    // No token: authenticated routes would only measure 401s.
    // Sleep so the VU ramp still shapes load on health only.
    sleep(1);
    return;
  }
  const headers = authHeaders();

  const topics = record(http.get(
    `${BASE_URL}/api/v1/questions/topics?subject=Physics`,
    { headers, tags: { name: 'GET /api/v1/questions/topics' } },
  ));
  check(topics, {
    'topics 200 or 429': (r) => r.status === 200 || r.status === 429,
    'topics has list': (r) => r.status !== 200 || Array.isArray(r.json('topics')),
  });

  const board = record(http.get(
    `${BASE_URL}/api/v1/users/leaderboard?limit=20`,
    { headers, tags: { name: 'GET /api/v1/users/leaderboard' } },
  ));
  check(board, {
    'leaderboard 200 or 429': (r) => r.status === 200 || r.status === 429,
    'leaderboard has rows': (r) =>
      r.status !== 200 || Array.isArray(r.json('leaderboard')),
    // Privacy invariant under load: uids must never leak
    // (users.py get_leaderboard, SEC-13).
    'leaderboard no uid field': (r) =>
      r.status !== 200 || !String(r.body).includes('"uid"'),
  });

  sleep(1); // ~1 read-pair/sec/user — a busy student, not a bot
}

export function aiScenario() {
  // Reached only when INCLUDE_AI=1. See the paid-API warning at
  // the top of this file before enabling.
  if (TOKENS.length === 0) {
    sleep(1);
    return;
  }
  const res = record(http.post(
    `${BASE_URL}/api/v1/questions/chat`,
    JSON.stringify({
      doubt: 'Load test probe: why is acceleration zero at constant velocity?',
      question: '',
      correctAnswer: '',
      options: [],
    }),
    {
      headers: { ...authHeaders(), 'Content-Type': 'application/json' },
      tags: { name: 'POST /api/v1/questions/chat' },
      timeout: '70s', // backend LLM timeout is 60s; don't cut early
    },
  ));
  check(res, {
    // 429 = per-user LLM budget exhausted (expected with one
    // token after ~20 calls/10min); 200 = real paid answer.
    'chat 200 or 429': (r) => r.status === 200 || r.status === 429,
    'chat has reply': (r) => r.status !== 200 || typeof r.json('reply') === 'string',
  });
}

export function handleSummary(data) {
  const lines = [
    '',
    '=== JEE Solver load test summary ===',
    `Target: ${BASE_URL}  AI scenario: ${INCLUDE_AI ? 'ON (paid calls!)' : 'off'}`,
    `Tokens: ${TOKENS.length} (1 token = 1 rate-limit bucket; rotate for multi-user)`,
  ];
  const rl = data.metrics.rate_limited_responses;
  if (rl && rl.values && typeof rl.values.count === 'number') {
    lines.push(`429 rate-limited responses: ${rl.values.count} (limiter working, not an outage)`);
  }
  const se = data.metrics.server_error_rate;
  if (se && se.values && typeof se.values.rate === 'number') {
    lines.push(`5xx rate: ${(se.values.rate * 100).toFixed(2)}% (threshold < 1%)`);
  }
  lines.push('Full metrics: use --summary-export=summary.json for the raw data.');
  lines.push('');
  return { stdout: lines.join('\n') + '\n' };
}
