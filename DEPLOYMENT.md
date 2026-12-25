# Deployment checklist — JEE Solver Backend (owner steps)

Everything in this file needs the project owner's accounts
(Firebase Console, GitHub settings, hosting/Redis providers).
Code-side work is done; these steps are what make it real in
production. Work top to bottom — the first two items are urgent
and independent of any deploy.

## 1. Revoke the old Firebase Admin key (urgent)

A Firebase service-account key was once committed to this public
repo. Until it is revoked, anyone who cloned the repo may hold
full Admin access to the Firebase project.

1. Firebase Console → Project Settings → Service Accounts →
   delete/revoke that key.
2. Issue a new key and put it **only** in the hosting provider's
   secret store as `FIREBASE_SERVICE_ACCOUNT_JSON` (single-line
   JSON), or mount it outside the repo and set
   `GOOGLE_APPLICATION_CREDENTIALS`. Never commit it, never put it
   in an image layer or a build arg.
3. In the repo, remove the file from the tree without opening it:
   `git rm serviceAccountKey.json` (then commit via PR).
4. Decide on history purge: the key remains in Git history until
   history is rewritten (force-push; every clone breaks). After
   revocation the historical key is useless, so purge is hygiene,
   not an emergency — but if you do it, combine it with the Git
   LFS migration in §7 so history is rewritten only once.

## 2. Deploy Firestore rules

`firestore.rules` + `firebase.json` in this repo are the reviewed
rules (default deny, owner-only data, coin/score/unlock fields
writable only via this backend, battle documents read-only to
participants). They do not deploy themselves.

1. Firebase Console → Firestore → Rules: read the **live** rules
   first and diff them mentally against `firestore.rules`. If the
   live rules are open (`allow read, write: if true` or only
   `auth != null`), treat that as an incident until replaced.
2. Deploy: `firebase deploy --only firestore:rules` (or paste the
   file into the console) and verify the console shows the new
   rules.
3. Smoke-test as a real user: login, dashboard, store, mock,
   assessment, battle — all must work under the new rules.

## 3. Environment variables (hosting secret/env store)

Every variable the code reads (verified against `main.py` and
`app/core/*`; `.env.example` mirrors this list). "Test vs live":
there is no separate test-mode switch in code — a test/staging
deployment is simply a separate deployment with its own Firebase
project, its own AI keys and `APP_ENV` not set to `production`.
Never point a test deployment at the live Firebase project: the
Admin credential has full database access.

| Variable | Required | Secret? | Where it is set | Test vs live |
|---|---|---|---|---|
| `FIREBASE_SERVICE_ACCOUNT_JSON` | one of these two | **yes — full DB access** | hosting secret store, runtime only | separate key per Firebase project; test project key in test deploy only |
| `GOOGLE_APPLICATION_CREDENTIALS` | one of these two | path only, file is secret | runtime env; file mounted outside repo/image | same rule as above |
| `GEMINI_API_KEY` | yes, for AI routes | **yes** | secret store, runtime | use a separate key/quota for test so load tests cannot burn live quota |
| `GROQ_API_KEY` | no (quiz/chat fallback) | **yes** | secret store, runtime | separate key for test, same reason |
| `REDIS_URL` | before >1 instance/worker | **yes** (contains password) | secret store, runtime | separate Redis (or DB index) per environment |
| `SENTRY_DSN` | no (off when unset) | treat as secret | secret store, runtime | separate Sentry project/environment per deploy |
| `ALLOWED_ORIGINS` | in production | no | runtime env | test: test frontend origin; live: exact live https origin(s), no wildcard |
| `APP_ENV` | `production` on live | no | runtime env | `development`/`test` elsewhere; production tightens startup validation |
| `LOG_LEVEL` | no (default `INFO`) | no | runtime env | `DEBUG` locally only; `INFO`/`WARNING` live |
| `HEALTH_DEEP_CHECK` | no (default off) | no | runtime env | enable on live if the platform has a readiness probe (runbook §9) |
| `LLM_RATE_LIMIT_MAX_REQUESTS` / `_WINDOW_SECONDS` / `_HEAVY_WEIGHT` | no (20 / 600 / 4) | no | runtime env | raise only in test; live values are the abuse/cost ceiling |
| `WRITE_RATE_LIMIT_*` / `READ_RATE_LIMIT_*` | no (120/60s, 300/60s) | no | runtime env | same in both unless testing limits |
| `MAX_IMAGE_UPLOAD_MB` / `MAX_IMAGE_UPLOAD_BYTES` / `MAX_IMAGE_PIXELS` | no (10 MB / — / 25 MP) | no | runtime env | same in both |
| `MAX_REQUEST_BODY_BYTES` | no (12 MB; JSON capped 256 KB) | no | runtime env | same in both |
| `GEMINI_TIMEOUT_SECONDS` | no (25) | no | runtime env | same in both |
| `FAISS_INDEX_PATH` | no (RAG off when unset) | no, but the index is trusted code-adjacent data (pickle) | runtime env + mounted index | only an index you built; never download one |
| `EXPLANATION_RATE_LIMIT_*` | no (90/600s) | no | runtime env | same in both |
| `UNAUTH_RATE_LIMIT_*`, `UNAUTH_TOKEN_REPLAY_LIMIT`, `TRUST_PROXY_HEADERS` | no (30/300s, 10, off) | no | runtime env | `TRUST_PROXY_HEADERS=true` only behind a trusted proxy (§5) |
| `BATTLE_DAILY_COIN_CAP` / `AI_MAX_OUTPUT_TOKENS` | no (300 / 2048) | no | runtime env | live values are the anti-farming/cost ceiling |
| `LEADERBOARD_CACHE_TTL_SECONDS` | no (30) | no | runtime env | same in both |
| `NOTIFICATION_EMAIL_PROVIDER` / `NOTIFICATION_PUSH_PROVIDER` | no (no adapter yet) | name only | runtime env | unset until a provider adapter lands |
| `AUTH_CHECK_REVOKED` | no (default true) | no | runtime env | revoked/disabled tokens rejected immediately |
| `TRUSTED_PROXY_HOPS` | no (default 1) | no | runtime env | only with `TRUST_PROXY_HEADERS=true` |
| `READY_CACHE_SECONDS` | no (default 30) | no | runtime env | deep-ready result cache |
| `ADMIN_ALLOWED_UIDS` / `METRICS_ALLOWED_UIDS` | no | no | runtime env | operator uids for `/api/v1/admin/*` + `/api/v1/metrics` (one shared gate; or grant the `admin` claim via `scripts/set_admin_claim.py`) |
| `GEMINI_MODEL` / `EMBEDDING_MODEL_REVISION` | no | no | runtime env | model override / RAG embedding pin |

Startup validates the environment and fails fast with variable
**names** (never values) if something is wrong — a crash loop on
first deploy usually means this list, read the logs. There are no
payment keys: coins are earned, never bought, so no test/live
payment mode exists to configure.

## 4. Redis (required before scaling past one instance)

Without `REDIS_URL`, rate limits are per-instance: N instances =
N× the intended AI budget. Before running more than one instance
or uvicorn worker:

1. Provision managed Redis (Upstash / Redis Cloud / Memorystore…)
   with TLS.
2. Set `REDIS_URL=rediss://…` in the secret store (it contains a
   password — treat it as a secret).
3. Only then raise workers/instances (the Dockerfile defaults to
   one worker for exactly this reason).

## 5. Deploy + smoke test

Either run the Docker image (`Dockerfile`; all config is runtime
env, `$PORT` is honoured, it runs non-root and health-checks
`/api/v1/health`) or `uvicorn main:app` on your platform. If you
run uvicorn yourself, add `--no-server-header` (the Dockerfile
already does) so no `server: uvicorn` banner is sent.

Firestore deploy steps that only the owner can do: deploy
`firestore.rules` and `firestore.indexes.json`
(`firebase deploy --only firestore:rules,firestore:indexes`) --
the indexes file includes `quizResults (userId, completedAt)`,
which dashboard/progress/results/revision queries require.
Optionally add Firestore TTL policies on `expiresAt` in
`quizSessions`, `mockAttempts`, `assessmentAttempts`, `battles`,
`notifications` and `progressRecords` so expired docs delete
themselves (expiry is enforced in code either way). Schedule
`python scripts/notification_worker.py --once` (plus `--reminders`
daily / `--weekly` weekly) on cron/Cloud Scheduler for the
notification outbox retry + reminder/weekly creators.

Behind a proxy that sets/strips `X-Forwarded-For` itself, set
`TRUST_PROXY_HEADERS=true` so the per-IP failed-auth throttle
(`UNAUTH_RATE_LIMIT_*`) keys on the real client IP; never set it
when clients can reach the app directly (the header is spoofable).
A proxy/CDN IP rate limit remains the outer layer for
unauthenticated floods.

Health contract: `GET /api/v1/health` is public (no auth) and
returns `200 {"status": "ok", "message": "API is running"}` when
the process is up. It is a liveness check only — it deliberately
does not call Firebase/Gemini/Redis, so point load-balancer health
checks at it, and alert on 5xx rate / error logs separately.

Readiness: `GET /api/v1/ready` is shallow by default; set
`HEALTH_DEEP_CHECK=true` for Firestore/Redis deep checks
(503 on failure, check names only). Optional error
tracking: set `SENTRY_DSN` (unset = off, PII scrubbed).

First-deploy smoke (real account): login → session sync → mock
start/submit → assessment → store catalog/purchase/avatar →
battle matchmake → mentor/photo AI. Confirm coins move exactly
once and no flow needs a second submit.

## 6. GitHub repository settings (owner, one-time)

- **Branch protection on `main`:** require a pull request before
  merging; require status checks to pass (CI `test` + `docker`,
  and CodeQL once it has run); require branches to be up to date;
  block force pushes and branch deletion; apply to administrators
  if you are the only maintainer and want the same discipline.
- **Dependabot:** enable alerts + security updates (Settings →
  Code security). Version-update PRs are already configured in
  `.github/dependabot.yml`.
- **Secret scanning + push protection:** enable both (Settings →
  Code security). Push protection is what stops the next committed
  key at `git push` time.
- **Private vulnerability reporting:** enable it so SECURITY.md's
  reporting path works.
- **Code scanning:** this repo ships `.github/workflows/codeql.yml`;
  do not also enable default setup, or scans will duplicate.

## 7. Git LFS migration for knowledge_base PDFs (owner decision)

`.gitattributes` already tracks `*.pdf` in LFS for **new** commits.
The ~89 MB of PDFs already in history stay as blobs until migrated:

```bash
git lfs install
git clone <backend-repo-url> jee-solver-backend-backup   # backup first
cd jee-solver-backend
git lfs migrate import --include="*.pdf" --everything
git lfs ls-files
git count-objects -vH
git push --force-with-lease origin main   # + rewritten refs/tags
git lfs push origin main
```

This rewrites history (all SHAs change; everyone re-clones), so
announce it, and combine with the key-history purge (§1.4) if you
are doing both. CI intentionally does not fetch LFS objects —
tests mock everything and need no PDFs.

## 8. Optional: RAG / store feature flips

- `premium_rag` and `hard_mock` store items are `coming_soon` and
  cannot be bought. Flip them in the server catalog only when the
  feature actually works: RAG needs a FAISS index you built
  (`build_brain.py`, `FAISS_INDEX_PATH`, heavy deps installed in
  the deployment — see `requirements.txt` header; only load an
  index you built, it uses pickle deserialisation) and the
  advanced mock needs a reviewed advanced question set.
- Pre-existing unlock holders of those items from before they were
  marked coming-soon: decide refund/compensation; their unlock
  records still exist.

## 9. Runbooks — running it after launch (owner setup)

The code ships the hooks (health/readiness endpoints, structured
logs with request ids, env-gated Sentry). The alerting itself lives
in the owner's monitoring accounts and does not exist until set up
below. Nothing in this section is verified live yet.

### 9.1 Uptime / monitoring alerts

- **Liveness:** point an external uptime monitor (UptimeRobot,
  Better Stack, platform health check — owner's choice) at
  `GET https://<backend-domain>/api/v1/health` every 1–5 minutes.
  It is public, cheap and calls no external service, so a failure
  means the process/platform is down, not that Firebase is slow.
  Alert when it fails 2–3 checks in a row (avoid paging on one
  blip); also monitor the frontend root URL the same way.
- **Readiness (optional, deeper):** set `HEALTH_DEEP_CHECK=true`
  and monitor `GET /api/v1/ready` separately if you want an alert
  when Firestore or Redis is unreachable (503, check names only).
  Do **not** wire load-balancer liveness to deep `/ready`: a
  Firebase outage would then restart healthy instances. Keep LB
  liveness on `/health`; use `/ready` for alerting or a platform
  readiness probe only. Note deep checks cost a Firestore read per
  hit — keep the interval ≥1 minute.
- **What health cannot see:** AI provider outage/quota exhaustion
  (health stays green while every doubt fails), rising 429s, and
  slow responses. Cover those with the error-rate alert in §9.3
  and by watching provider quota in the Gemini/Groq consoles.
  `aiKeyConfigured: missing` in deep `/ready` is the one AI signal
  available — alert if it ever appears in production.

### 9.2 Logging: search and retention

- Logs go to **stdout** as structured lines:
  `time level logger [req=<request-id>] message`, level via
  `LOG_LEVEL` (default `INFO`). Every response carries
  `X-Request-ID`; a student reporting a failure can be traced by
  searching the platform log viewer for that id. Query strings are
  never logged; request bodies, tokens and uids are not logged.
- Search recipes in the platform viewer: `req=<id>` for one
  request; `ERROR` / `Unhandled error` for crashes; `429` volume
  for abuse or a too-tight limit; `Redis rate-limit store
  unavailable` means rate limiting has fallen back to per-instance
  (fix Redis before scaling); startup `Invalid environment
  configuration` names the offending variables.
- **Retention is the platform's setting, not the app's.** Owner:
  set log retention deliberately (e.g. 30 days) in the hosting
  provider; the default on some platforms is hours, which is too
  short to investigate a student complaint. Logs contain no
  secrets by design, but treat exports as internal anyway.

### 9.3 Error tracking alerts (Sentry)

- Backend: set `SENTRY_DSN`; frontend: set
  `NEXT_PUBLIC_SENTRY_DSN` **at build time** (it is inlined into
  the bundle; changing it means rebuilding — and the frontend
  Docker build must receive it as a build arg). Unset on either
  side = fully off, no SDK load, no network call. Events are
  PII-scrubbed in code (`send_default_pii=False`, auth/cookie
  headers, query string, body and user removed).
- Owner setup in Sentry: one project per side (or one project,
  two environments — but keep test and live in separate
  environments), then alert rules: (a) any **new** issue in
  production → notify immediately; (b) error volume spike
  (e.g. >20 events in 10 minutes, tune after a week of baseline);
  (c) regression (resolved issue reappears). Route alerts to a
  channel a human actually reads; an unread alert is no alert.
- Verify once after setup: trigger a harmless test error in a
  test deployment and confirm the event arrives scrubbed and the
  alert fires. This has not been done against a live Sentry yet.

### 9.4 Storage: uploads and PDFs (current state)

- **Student photo uploads are not stored.** Examiner/photo-solve
  images are validated (real image, ≤10 MB, ≤25 megapixels, EXIF
  stripped), sent to the model, and discarded. There is no
  Firebase Storage usage in either repo and no uploads bucket to
  secure, back up or clean. If a future feature needs to keep
  uploads, that is new work: bucket + rules (owner-only paths),
  retention/deletion policy, and a privacy note — do not bolt it
  on silently.
- **Textbook PDFs** (`knowledge_base/`, ~89 MB in Git history) are
  only for the optional FAISS RAG index; they are not in the
  Docker image and are not served to students. Owner steps if RAG
  is ever enabled: build the index with `build_brain.py`, mount
  index (and PDFs if needed) read-only, set `FAISS_INDEX_PATH`,
  install the heavy RAG deps in the deployment (see
  `requirements.txt` header). Only load an index you built —
  loading is pickle deserialisation.
- **Database backup:** Firestore is the only state. Owner: enable
  Firestore scheduled backups / PITR in the Firebase console
  (plan-dependent) and test one restore into a scratch project.
  No backup is configured by anything in this repo; until the
  owner enables it, a bad deploy or accidental deletion has no
  undo. This is the single biggest "Run" gap.

### 9.5 Scaling: first limit and next steps

Order of limits (full reasoning in ARCHITECTURE.md "What breaks
first at 10× traffic"):

1. **Now (single instance):** one uvicorn worker, in-memory rate
   limits. Correct and sufficient for launch-scale traffic.
2. **First scaling step — Redis, then workers:** provision managed
   Redis with TLS, set `REDIS_URL=rediss://…`, verify in logs that
   the fallback warning never appears, *then* raise workers/
   instances. Raising instances before Redis multiplies every
   per-user AI budget by the instance count (cost/abuse hole).
3. **AI quota before server capacity:** watch Gemini quota/billing
   alerts; raise quota and consider caching repeated explanations
   before adding instances — AI calls, not CPU, are the ceiling.
4. **Firestore read cost:** when leaderboard/analytics reads show
   up in the Firebase bill, move to pre-aggregated counters /
   snapshot documents instead of streaming collections per request.
5. **Battle matchmaking** contention degrades gracefully (waiting
   expiry); revisit only if matchmaking failure rate is measured
   high with real players online.

Rollback for any deploy: redeploy the previous image/commit;
Firestore data written by a bad deploy is why §9.4 backups matter.
There is no feature-flag system; `coming_soon` store items and
env-gated Sentry/RAG are the only switches.
