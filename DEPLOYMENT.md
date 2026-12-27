# Deployment checklist — JEE Solver Backend (owner steps)

Everything in this file needs the project owner's accounts
(Firebase Console, GitHub settings, hosting/Redis providers).
Code-side work is done; these steps are what make it real in
production. Work top to bottom — the first two items are urgent
and independent of any deploy.

## 1. Rotate + revoke the old Firebase Admin key (urgent)

A Firebase service-account key was once committed to this public
repo. The file is no longer in the tree (verify, do not assume:
`git ls-files | grep -i serviceaccount` must print nothing), but
the key remains in Git history. Until it is revoked, anyone who
cloned the repo may hold full Admin access to the Firebase
project. **Order matters**: revoking first takes the live backend
down if it still uses that key. Rotate in this order --
inventory, new key, switch env, verify, then revoke -- unless
you see evidence of active abuse (step 0.3), in which case
revoke immediately and accept the downtime.

0. **Inventory (before touching anything).**
   1. Firebase Console -> Project Settings -> Service Accounts:
      list the existing keys; identify the leaked one by
      creation date. Keep key ids in a private note only --
      never in chat, issues, or this repo.
   2. List every place the old key is used: backend hosting env,
      notification worker/cron, local scripts
      (`generate_questions.py`, `scripts/*`), anywhere else. CI
      does not use it (tests mock Firebase).
   3. Google Cloud Console -> IAM -> Audit Logs: check the
      service account's recent activity. Unknown IPs/operations
      = incident: skip to step 4 (revoke now), then do steps
      1-3 to bring the backend back on a new key.
1. **Issue a new key.** Prefer a dedicated service account for
   the backend with least-privilege roles; test/staging gets its
   own project/key (see section 3). Put the new key **only** in
   the hosting provider's secret store as
   `FIREBASE_SERVICE_ACCOUNT_JSON` (single-line JSON), or mount
   it outside the repo (`chmod 600`) and set
   `GOOGLE_APPLICATION_CREDENTIALS`. The downloaded file is named
   `<project>-firebase-adminsdk-<random>.json` -- `.gitignore`
   covers that shape now, but never leave it in the repo folder,
   an image layer, a build arg, chat, or email; delete the local
   download copy when done.
2. **Switch every consumer** from the inventory (0.2) to the new
   key and restart/redeploy each so the new process picks it up
   (`init_firebase()` runs at startup and fails closed).
3. **Verify before revoking:** `GET /api/v1/health` and
   `/api/v1/ready` green; real-account login + session sync; one
   Firestore read+write flow (mock or quiz submit); logs free of
   credential/config errors; audit log shows the new key in use.
   Rollback at this point is just switching env back -- which is
   why the old key is not revoked yet.
4. **Revoke the old key** in the console (delete it). This is
   the moment the history copy becomes useless. Monitor auth/
   Firestore errors and failed attempts with the old key
   afterwards. Record completion here with a date (never the
   key value/id): _old key revoked: NOT YET (owner to fill in)._
5. **Decide on the other secrets from that era.** If
   `NVIDIA_API_KEY`, `GROQ_API_KEY`, or a Redis password ever
   entered the repo or a committed `.env`, rotate them the same
   way; a history scan (gitleaks over all refs) is how you
   confirm. Also verify Firebase web API key restrictions
   (HTTP referrer / API restrictions) in the console -- the web
   key is a public identifier, restrictions are its protection.
6. **History purge decision (after revocation, hygiene only).**
   Revocation is the fix; purge only cleans scanner alerts and
   new clones, and cannot recall existing clones/forks. Not
   purging is a valid choice for a small team. If you purge:
   announce a freeze, keep an offline mirror backup, use
   `git filter-repo --invert-paths --path serviceAccountKey.json`
   on a fresh mirror clone, expire reflogs + gc, force-push all
   branches/tags (branch protection temporarily relaxed), expect
   every SHA to change and all clones/PRs to be recreated, and
   combine with the Git LFS migration in section 7 so history is
   rewritten only once.
7. **Keep it from recurring.** Guards now in the repo:
   `.gitignore`/`.dockerignore` credential filename patterns
   (including `*firebase-adminsdk*.json`), a stdlib secret-scan
   test in the suite (`tests/test_no_secrets.py`, runs in CI),
   and `.githooks/pre-commit` (enable per clone:
   `git config core.hooksPath .githooks`). Owner side: enable
   GitHub secret scanning + **push protection** (section 6) and
   record the verified date here: _push protection verified:
   NOT YET (owner to fill in)._ Rotation policy: rotate the
   Admin key at least every 90 days and whenever a team member
   with access leaves; the owner is responsible.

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
| `NVIDIA_API_KEY` | yes, for AI routes | **yes** | secret store, runtime | Nemotron VL main model; free tier |
| `GROQ_API_KEY` | no (backup provider) | **yes** | secret store, runtime | Groq backup when Nemotron fails; free tier |
| `REDIS_URL` | before >1 instance/worker | **yes** (contains password) | secret store, runtime | separate Redis (or DB index) per environment |
| `SENTRY_DSN` | no (off when unset) | treat as secret | secret store, runtime | separate Sentry project/environment per deploy |
| `ALLOWED_ORIGINS` | in production | no | runtime env | test: test frontend origin; live: exact live https origin(s), no wildcard |
| `APP_ENV` | `production` on live | no | runtime env | `development`/`test` elsewhere; production tightens startup validation |
| `LOG_LEVEL` | no (default `INFO`) | no | runtime env | `DEBUG` locally only; `INFO`/`WARNING` live |
| `HEALTH_DEEP_CHECK` | no (default off) | no | runtime env | enable on live if the platform has a readiness probe (runbook §9) |
| `LLM_RATE_LIMIT_MAX_REQUESTS` / `LLM_RATE_LIMIT_WINDOW_SECONDS` / `LLM_RATE_LIMIT_HEAVY_WEIGHT` | no (20 / 600 / 4) | no | runtime env | raise only in test; live values are the abuse/cost ceiling |
| `WRITE_RATE_LIMIT_MAX_REQUESTS` / `WRITE_RATE_LIMIT_WINDOW_SECONDS` / `READ_RATE_LIMIT_MAX_REQUESTS` / `READ_RATE_LIMIT_WINDOW_SECONDS` | no (120/60s, 300/60s) | no | runtime env | same in both unless testing limits |
| `MAX_IMAGE_UPLOAD_MB` / `MAX_IMAGE_UPLOAD_BYTES` / `MAX_IMAGE_PIXELS` | no (10 MB / — / 25 MP) | no | runtime env | same in both |
| `MAX_REQUEST_BODY_BYTES` | no (12 MB; JSON capped 256 KB) | no | runtime env | same in both |
| `AI_TIMEOUT_SECONDS` | no (25) | no | runtime env | hard-capped at 25 in code; covers Nemotron + Groq backup together |
| `FAISS_INDEX_PATH` | no (RAG off when unset) | no, but the index is trusted code-adjacent data (pickle) | runtime env + mounted index | only an index you built; never download one |
| `EXPLANATION_RATE_LIMIT_MAX_REQUESTS` / `EXPLANATION_RATE_LIMIT_WINDOW_SECONDS` | no (90/600s) | no | runtime env | same in both |
| `UNAUTH_RATE_LIMIT_MAX_FAILURES`, `UNAUTH_RATE_LIMIT_WINDOW_SECONDS`, `UNAUTH_TOKEN_REPLAY_LIMIT`, `TRUST_PROXY_HEADERS` | no (30/300s, 10, off) | no | runtime env | `TRUST_PROXY_HEADERS=true` only behind a trusted proxy (§5) |
| `BATTLE_DAILY_COIN_CAP` / `AI_MAX_OUTPUT_TOKENS` | no (300 / 2048) | no | runtime env | live values are the anti-farming/cost ceiling |
| `LEADERBOARD_CACHE_TTL_SECONDS` | no (30) | no | runtime env | same in both |
| `NOTIFICATION_EMAIL_PROVIDER` / `NOTIFICATION_PUSH_PROVIDER` | no (no adapter yet) | name only | runtime env | unset until a provider adapter lands |
| `AUTH_CHECK_REVOKED` | no (default true) | no | runtime env | revoked/disabled tokens rejected immediately |
| `TRUSTED_PROXY_HOPS` | no (default 1) | no | runtime env | only with `TRUST_PROXY_HEADERS=true` |
| `READY_CACHE_SECONDS` | no (default 30) | no | runtime env | deep-ready result cache |
| `ADMIN_ALLOWED_UIDS` / `METRICS_ALLOWED_UIDS` | no | no | runtime env | operator uids for `/api/v1/admin/*` + `/api/v1/metrics` (one shared gate; or grant the `admin` claim via `scripts/set_admin_claim.py`) |
| `NVIDIA_MODEL` / `GROQ_MODEL` / `GROQ_VISION_MODEL` / `EMBEDDING_MODEL_REVISION` | no | no | runtime env | model overrides / RAG embedding pin |
| `PORT` | platform-injected | no | set by Render/Cloud Run, do not set manually there | local default 8000; Dockerfile start command binds `$PORT` |
| `QUESTION_POOL_LEGACY_SCAN` | after dedupe migration | no | runtime env | `off` only after the dedupe migration has stamped `reviewStatus` on every legacy `questions` row and that is verified; removes the legacy supplement query (double reads). Unset/`on` = legacy rows keep serving |

Where the AI keys come from (never invent or reuse a leaked one):

- **NVIDIA Nemotron (main):** https://build.nvidia.com -> open the
  Nemotron 3.5 Super VL model page -> "Get API Key". Copy the key
  once, straight into the host env store as `NVIDIA_API_KEY` (on
  Render: your service -> **Environment** -> **Add Environment
  Variable** -> key `NVIDIA_API_KEY`, value = the new key ->
  **Save Changes**, which redeploys). Do not paste it into the
  repo, chat, or frontend env. Free tier only.
  A missing/invalid key is safe but visible: AI routes answer
  `503 "AI service is not configured right now..."` and the raw
  provider error stays in server logs only.
- **Groq (backup provider):** https://console.groq.com/keys
  -> create key -> same host env store as `GROQ_API_KEY`.
- After changing either key, redeploy/restart and verify one AI
  route (e.g. JARVIS mentor ask) plus `/api/v1/health`.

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

**Render (current live host), exact settings:**

- Service type: Web Service, runtime **Docker** (repo `Dockerfile`)
  -- or Python runtime, build command `pip install -r requirements.txt`,
  start command either
  `uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1 --no-server-header`
  or the existing gunicorn command (gunicorn is in requirements.txt;
  it was missing once and every deploy died exit 127
  `gunicorn: command not found` while the old commit kept serving).
  One worker until `REDIS_URL` is set (§4).
- Health check path: `/api/v1/health` (the `/health` alias works
  too). Readiness: `/api/v1/ready` (alias `/ready`).
- Environment (§3 table is the full list; minimum for live):
  `APP_ENV=production`,
  `FIREBASE_SERVICE_ACCOUNT_JSON` (secret, §1) -- or a Render secret
  file named `serviceAccountKey.json` (mounted at
  `/etc/secrets/serviceAccountKey.json`, code loads it from there),
  `NVIDIA_API_KEY` (secret, NVIDIA Build -- §3),
  `GROQ_API_KEY` (secret, backup provider),
- `ALLOWED_ORIGINS` optional on Render: unset defaults to the live
  frontend origin `https://jee-solver-frontend.vercel.app`
  (+ localhost outside production). Set it only to change origins,
  comma-separate, never `*`.
  `ADMIN_ALLOWED_UIDS` and/or `METRICS_ALLOWED_UIDS` (operator
  uids; or the `admin` claim via `scripts/set_admin_claim.py`),
  `AI_TIMEOUT_SECONDS=25` (optional; hard cap 25),
  `HEALTH_DEEP_CHECK=true` (optional, deep `/ready`).
  Render injects `PORT` itself -- do not add it manually.
- After deploy, verify: `GET /api/v1/health` 200,
  `GET /api/v1/ready` 200, any protected route without a token
  401 (e.g. `/api/v1/users/leaderboard`, `/api/v1/admin/overview`),
  `/docs` + `/openapi.json` 404. If protected routes answer
  without a token or admin routes 404, an old build is still live
  -- redeploy the latest main and re-check.

Firestore deploy steps that only the owner can do: deploy
`firestore.rules` and `firestore.indexes.json`
(`firebase deploy --only firestore:rules,firestore:indexes`) --
the indexes file includes `quizResults (userId, completedAt)`,
which dashboard/progress/results/revision queries require.
Firestore TTL: put policies **only on `cleanupExpiresAt`**,
never on `expiresAt`. `cleanupExpiresAt` is set only while a
doc is abandoned-able and is nulled at the terminal transition,
so cleanup can never delete submitted/finished history:

| Collection | `cleanupExpiresAt` while in-flight | Terminal state |
|---|---|---|
| `quizSessions` | session expiry (+2h) | submitted -> `null` (result history kept) |
| `mockAttempts` | attempt expiry | submitted -> `null` |
| `assessmentAttempts` | attempt expiry | submitted -> `null` |
| `battles` + `battlePrivate` | created +24h (shared, no orphans) | finished -> `null` on both; cancelled -> +7 days on both |
| `notifications` | +180 days (genuine retention) | -- |
| `progressRecords` | +90 days (genuine retention) | -- |

Do NOT add an `expiresAt` TTL to `quizSessions`, `mockAttempts`,
`assessmentAttempts`, `battles`, or `battlePrivate`: older docs
still carry that field, and a TTL on it would delete submitted
attempts and finished battles (orphaning `battlePrivate`). If
such a policy already exists in the console, disable it before
anything else. Legacy docs without `cleanupExpiresAt` are never
TTL-deleted (code-side expiry still rejects them). Expiry is
enforced in code either way; TTL is only storage hygiene, and
deletion is not instant. Submitted/finished docs are retained
until a deliberate product retention decision says otherwise.
Index note: `firestore.indexes.json` declares
`quizSessions (uid, status, createdAtEpoch)` for the per-user
active-session cap (DB-20; the cap is best-effort until this index
is Enabled -- session creation never blocks on it). The older
two-field `quizSessions (uid, status)` composite is NOT declared;
after deploying indexes, delete that old composite manually in the
console if it still exists (do not delete the new three-field one)
-- removing an index from the file does not always remove the live
index. New declared indexes:
`userProgress (userId, kind)` and
`mistakeBank (userId, mastered, nextReviewDate)`, plus
single-field exemptions (`fieldOverrides`) for large embedded
fields no query uses. Schedule
`python scripts/notification_worker.py --once` (plus `--reminders`
daily / `--weekly` weekly) on cron/Cloud Scheduler for the
notification outbox retry + reminder/weekly creators.
Dedupe migration (ek sach, ek thikana; docs/DATABASE.md):
`python scripts/dedupe_migration.py` dry-run pehle (backup
docs/BACKUP.md), report verify karke hi `--apply`. Migration
legacy `questions` rows par `reviewStatus` stamp karta hai;
uske baad verify karke `QUESTION_POOL_LEGACY_SCAN=off` set
karne se pool fetch ki doosri (legacy) query aur double reads
band ho jaate hain. Sawal-load query → index map aur console
checklist docs/DATABASE.md mein hai. Roz 100 sawal:
admin panel/API `POST /api/v1/admin/questions/import` (100/call)
-> pending_review -> approve/bulk-review -> database quiz serve.

Behind a proxy that sets/strips `X-Forwarded-For` itself, set
`TRUST_PROXY_HEADERS=true` so the per-IP failed-auth throttle
(`UNAUTH_RATE_LIMIT_*`) keys on the real client IP; never set it
when clients can reach the app directly (the header is spoofable).
A proxy/CDN IP rate limit remains the outer layer for
unauthenticated floods.

Health contract: `GET /api/v1/health` is public (no auth) and
returns `200 {"status": "ok", "message": "API is running"}` when
the process is up. It is a liveness check only — it deliberately
does not call Firebase/AI providers/Redis, so point load-balancer health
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

## 8. Daily questions + database operations

- Roz 100 sawal: `python scripts/import_questions.py daily.json`
  (dry-run report) then `--apply`, or `POST
  /api/v1/admin/questions/import` (<=100/call). Every row needs an
  answer key + explanation (solution) and a JEE Main 2026 syllabus
  topic; rows land quarantined `pending_review`.
- Review in the admin panel (`GET /admin/questions/review` with
  cursor paging), approve the day's set with
  `POST /admin/questions/bulk-review`. Only approved rows serve.
- Database dedupe: `python scripts/dedupe_database.py` (dry-run
  report first, Firestore backup/export, then `--apply`).
- RAG textbook context is optional and off unless the owner builds
  a FAISS index (`build_brain.py`), mounts it read-only, installs
  the heavy deps and sets `FAISS_INDEX_PATH`. Only load an index
  you built — loading is pickle deserialisation. There is no
  Premium RAG / Advanced Mock store item.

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
  and by watching provider quota in the NVIDIA/Groq consoles.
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

- **Student photo uploads are not stored.** Photo-scanning (solve-image/photo-solve)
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
3. **AI quota before server capacity:** watch Nemotron/Groq free-tier quota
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
There is no feature-flag system; env-gated Sentry/RAG are the
only switches.
