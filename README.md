# JEE Solver — Backend API

FastAPI backend for the JEE Solver web app (the frontend lives in its
own repository, `jee-solver-frontend`). AI is used only for the
JARVIS voice mentor and photo scanning; every practice/mock
question loads from the reviewed question-bank database. It also
provides progress analytics from the student's real data and a
server-side coin economy (battles, store, mock tests, streaks,
leaderboard).

This README describes what the code actually does today, including
the parts that are limited or not finished yet — see
[Known limitations](#known-limitations).

## What it does

- **AI sirf JARVIS + photo scanning** (Nemotron VL main, Groq
  backup): JARVIS voice mentor (Hinglish replies) aur photo doubt
  solver. AI question/explanation/chat/examiner/flashcard
  generation band hai — purane raaste imaandaar 410 dete hain,
  sawal hamesha reviewed database bank se load hote hain.
- **Analytics from real data**: `/progress/*` and `/ml/*` aggregate
  the student's actual `quizResults` / `userProgress` records. A
  student with no data gets an explicit empty state
  (`has_data: false`, accuracy `null`) — never fabricated zeros, and
  there is no predicted score/rank because there is no trained model.
- **Server-side coin economy**: the client never decides coin
  amounts. Store prices/availability come from the server catalog,
  and mock/battle coins come from server-side scoring (below).
  Every award is idempotent (one battle / one mock attempt pays
  once).
- **Server-scored 1v1 battles**: `POST /api/v1/users/battle/matchmake`
  pairs two waiting players (waiting rooms expire after 60s; no
  bot, no rating), the server picks 5 questions without sending the
  answer key, enforces a 30-second deadline per question, scores
  answers (speed-scaled points, −20 wrong), decides the winner and
  awards coins once (win 50 / tie 25 / loss 10). Clients only read
  the public battle document and send answer indexes.
- **Assessment diagnostic**: `POST /api/v1/users/assessment/start`
  + `/submit` (+ `GET /assessment/history`) run a server-scored
  diagnostic on the reviewed question bank: subject-wise breakdown
  and weak topics, **no coins**, no rank/percentile claim.
- **Server-scored mock test**: `POST /api/v1/users/mock/start`
  returns questions **without** the answer key; `POST
  /api/v1/users/mock/submit` scores them (+4 correct / −1 incorrect /
  0 unattempted) and awards `50 + 2 × correct` coins, at most once
  per attempt and once per user per UTC day. The current question
  bank is **762 served questions** (Physics 244, Chemistry 278,
  Maths 240 — har JEE Main syllabus unit ke kam se kam 3) in
  `app/data/mock_question_bank.json` (765 rows total, 3
  Advanced-only kabhi serve nahi hote). Roz 100 naye sawal verified hokar bank raaste se judte hain
  jab tak Firestore pool sync ki pahunch na mile (docs/DATABASE.md). No percentile is computed (there is no
  cohort data to compute one from).
- **Store with enforced unlocks**: `GET /api/v1/users/store/catalog`
  is the source of truth for prices, availability and the user's
  unlocks. Avatar unlocks are enforced by
  `POST /api/v1/users/profile/avatar` (403 unless unlocked).
  Catalog mein sirf asal available items hain; jo feature hai
  nahi, woh becha ya vaada nahi hota.
- **Auth & abuse controls**: every API route except `/` and
  `/api/v1/health` requires a verified Firebase ID token; the uid
  always comes from the token. AI routes are rate-limited per user
  (weighted: heavy generation/vision routes cost more budget), and
  writes/expensive reads have their own per-user budgets. Image
  uploads are size/pixel capped and verified as real images;
  request bodies are capped. CORS is an explicit origin allowlist;
  internal errors are logged server-side and returned to clients
  as generic messages. Startup validates the environment and fails
  fast on misconfiguration (variable names only, never values).

## Tech stack

- Python 3.10+ (tested on 3.12), FastAPI, Pydantic
- Firebase Admin SDK (Firestore + ID-token verification)
- NVIDIA Nemotron 3.5 Super VL 120B (main) + Groq (backup), both
  over plain HTTPS behind `app/core/ai_client.py`; free tiers only
- Optional Redis as the shared rate-limit store (multi-instance)

## Setup

Prerequisites: Python 3.10+, a Firebase project (Firestore + Auth),
and API keys for NVIDIA Nemotron (and optionally Groq).

```bash
# from this repository's root (there is no backend/ subfolder here)
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env            # then fill in your own values
uvicorn main:app --reload --port 8000
```

The API is then at `http://localhost:8000` (`GET /api/v1/health`
should return `{"status": "ok", ...}`). Interactive docs are
intentionally disabled.

### Environment variables

Set these in `.env` for local development, or in your hosting
provider's secret/env store in production. Never commit real values,
and **never commit a Firebase service-account key file** — if a key
was ever committed, the project owner must revoke it in Firebase
Console → Project Settings → Service Accounts and issue a new one
that lives only in the secret store. The backend fails to start if
Firebase credentials are missing or invalid (fail-closed).

| Variable | Required | Purpose |
|---|---|---|
| `FIREBASE_SERVICE_ACCOUNT_JSON` | one of these two | Whole Firebase service-account JSON as a single-line value |
| `GOOGLE_APPLICATION_CREDENTIALS` | one of these two | Path to a credential file **outside** the repo |
| `NVIDIA_API_KEY` | yes, for AI routes | NVIDIA API key (Nemotron VL, main model) |
| `GROQ_API_KEY` | no | Groq key; enables the Groq backup provider |
| `ALLOWED_ORIGINS` | in production | Comma-separated explicit frontend origins for CORS (default `http://localhost:3000`; `*` is ignored) |
| `REDIS_URL` | multi-instance only | Shared rate-limit store, e.g. `redis://localhost:6379/0`. Unset = in-memory limiter (single instance) |
| `LLM_RATE_LIMIT_MAX_REQUESTS` | no | AI budget units per user per window (default 20) |
| `LLM_RATE_LIMIT_WINDOW_SECONDS` | no | Rate-limit window (default 600) |
| `LLM_RATE_LIMIT_HEAVY_WEIGHT` | no | Budget units a heavy AI route costs (default 4) |
| `MAX_IMAGE_UPLOAD_MB` / `MAX_IMAGE_UPLOAD_BYTES` / `MAX_IMAGE_PIXELS` | no | Upload caps (defaults 10 MB / 25 megapixels; `_BYTES`, if set, wins over `_MB`) |
| `APP_ENV` | in production | `development` (default) / `test` / `production`. Production tightens startup validation (https CORS origins only, no localhost/wildcard) |
| `LOG_LEVEL` | no | `DEBUG`/`INFO` (default)/`WARNING`/`ERROR`/`CRITICAL` |
| `WRITE_RATE_LIMIT_MAX_REQUESTS` / `WRITE_RATE_LIMIT_WINDOW_SECONDS` | no | Per-user write budget (defaults 120 per 60s) |
| `READ_RATE_LIMIT_MAX_REQUESTS` / `READ_RATE_LIMIT_WINDOW_SECONDS` | no | Per-user expensive-read budget (defaults 300 per 60s) |
| `AI_TIMEOUT_SECONDS` | no | AI call timeout, both providers together (default 25, hard cap 25) |
| `NVIDIA_MODEL` / `GROQ_MODEL` | no | Model overrides (defaults: Nemotron 3.5 Super VL 120B / qwen3.8-27b) |
| `MAX_REQUEST_BODY_BYTES` | no | Overall request body cap (JSON bodies are additionally capped at 256 KB) |
| `FAISS_INDEX_PATH` | no | Path to a FAISS index **you built and trust** (loading uses pickle deserialisation). Unset = RAG off |
| `EXPLANATION_RATE_LIMIT_MAX_REQUESTS` / `_WINDOW_SECONDS` | no | Explanation bucket, separate from shared LLM budget (defaults 90 per 600s) |
| `UNAUTH_RATE_LIMIT_MAX_FAILURES` / `_WINDOW_SECONDS`, `UNAUTH_TOKEN_REPLAY_LIMIT` | no | Per-IP failed-auth throttle (defaults 30 per 300s, replay 10) |
| `TRUST_PROXY_HEADERS` | behind trusted proxy only | Trust `X-Forwarded-For` for the IP throttle; never set when clients reach the app directly |
| `BATTLE_DAILY_COIN_CAP` | no | Max battle coins per user per UTC day (default 300, 0 = off) |
| `AI_MAX_OUTPUT_TOKENS` | no | Hard cap on AI output tokens per call (default 4096; step-wise answer calls floor at 4096) |
| `SENTRY_DSN`, `HEALTH_DEEP_CHECK`, `LEADERBOARD_CACHE_TTL_SECONDS` | no | Error tracking (off unset), deep `/ready` checks, leaderboard cache TTL (default 30s) |
| `NOTIFICATION_EMAIL_PROVIDER` / `NOTIFICATION_PUSH_PROVIDER` | no | Provider names; no adapter implemented yet — unset keeps email/push in the outbox as `not_configured` |

### Firestore rules

`firestore.rules` + `firebase.json` in this repo are the reviewed
security rules (default deny, owner-only user data, coin/balance/
unlock fields writable only via this backend). They do **not**
deploy themselves: the project owner must review them against the
live console rules, deploy (`firebase deploy --only
firestore:rules` or paste into Firebase Console → Firestore →
Rules), and verify the live rules there.

### Legacy coin migration

Older clients stored balances at `users/{uid}.stats.jeeCoins`; the
economy now uses top-level `jeeCoins`. The API merges the stranded
balance automatically, exactly once, on the user's first server
call (`POST /api/v1/users/session/sync` and every coin-touching
endpoint). To backfill everyone at once (e.g. so the leaderboard is
correct immediately), the owner can run:

```bash
python scripts/migrate_legacy_coins.py           # dry-run, writes nothing
python scripts/migrate_legacy_coins.py --apply   # actually merge
```

It is idempotent and uses the same env credentials as the API.

### Admin panel API + granting admin

`GET /api/v1/admin/overview`, `GET /api/v1/admin/questions/review`,
`POST /api/v1/admin/questions/{id}/approve|reject` and
`GET /api/v1/admin/users` are the operator surface (real counts,
the quarantined AI-question review queue with approve/reject +
audit fields, and a bounded non-sensitive user list; see
[API.md](API.md)). There is no admin UI in the frontend yet.
Access needs the `admin` custom claim on the verified token, or a
uid listed in `ADMIN_ALLOWED_UIDS` / `METRICS_ALLOWED_UIDS` — the
same gate as `GET /api/v1/metrics`. A signed-in student gets 403.

Grant or remove the claim (owner only, env credentials like the
API; existing claims are preserved, no secret is printed):

```bash
python scripts/set_admin_claim.py --email owner@example.com
python scripts/set_admin_claim.py --uid <firebase-uid> --remove
```

The claim applies on the user's next token refresh (re-login, or
within ~1h); add `--revoke-sessions` to force re-login everywhere
immediately. Separately, `POST /api/v1/auth/logout` revokes the
caller's own refresh tokens server-side, so a copied token dies at
logout instead of living until expiry.

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

All tests mock Firebase/Nemotron/Groq/Redis — no real service is
called and no real credential is needed.

CI (`.github/workflows/ci.yml`) runs on every PR and on `main`:
the test suite with a coverage report + floor, `pip-audit` on
runtime + dev requirements (blocking, with one named Pillow
exception — see Known limitations), and a Docker image build +
fail-closed smoke test. CodeQL runs alongside; Dependabot proposes
weekly dependency, GitHub Actions and Docker base-image updates.
See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md)
and the owner checklist in [DEPLOYMENT.md](DEPLOYMENT.md).

## Observability

- **Health (liveness):** `GET /api/v1/health` is public (no auth)
  and returns `200 {"status": "ok", "message": "API is running"}`
  when the process is up. It deliberately does not call
  Firebase/AI providers/Redis — point load-balancer health checks at it,
  and alert on 5xx rate / error logs separately. The Docker
  `HEALTHCHECK` uses the same route.
- **Logs:** structured lines to stdout
  (`time level logger [req=<id>] message`), level via `LOG_LEVEL`.
  Every response carries an `X-Request-ID` header (echoed if the
  client sends a well-formed one) so a client-visible failure can
  be traced to server logs. Query strings are never logged.
- **Readiness:** `GET /api/v1/ready` is public and shallow by
  default (`200 {"status": "ready", "checks": {"config": "ok"}}`,
  no external calls). Set `HEALTH_DEEP_CHECK=true` to also check
  Firestore reachability and (when `REDIS_URL` is set) Redis ping;
  a failed deep check returns `503` with check names only — never
  exception details or secrets. Keep load-balancer liveness on
  `/api/v1/health`; use `/ready` only if your platform has a
  separate readiness probe.
- **Errors:** clients always get generic messages; details stay in
  server logs. Error tracking is env-gated: set `SENTRY_DSN` to
  enable Sentry (initialised in `main.py` before the routers,
  `send_default_pii=False`, tokens/cookies/uid scrubbed from every
  event); unset means the SDK is not even imported.

## API overview

All routes are under `/api/v1` and (except `/`, `/api/v1/health`
and `/api/v1/ready`)
require `Authorization: Bearer <Firebase ID token>`.

| Area | Routes |
|---|---|
| Questions | `GET /questions/topics`, `POST /questions/generate-quiz`, `POST /questions/bank-quiz`, `POST /questions/quiz-submit`, `POST /questions/generate-explanation`, `POST /questions/chat`, `POST /questions/record-progress` |
| Photo scanning | `POST /solutions/solve-image`, `POST /rag/photo-solve` (image upload); `POST /examiner/check-attempt` band (410) |
| Mentor | `POST /mentor/ask` |
| Band AI generation | `POST /rag/generate-mock-test`, `POST /rag/generate-flashcards`, `POST /questions/chat`, `POST /questions/generate-explanation` — sab imaandaar 410 |
| Progress / ML | `GET /progress/overall/{uid}`, `/progress/weekly/{uid}`, `/progress/topic-heatmap/{uid}`, `/progress/subject/{uid}`, `GET /ml/performance-analysis/{uid}`, `/ml/recommendations/{uid}` |
| Users / economy | `POST /users/session/sync`, `POST /users/update-coins`, `GET /users/store/catalog`, `POST /users/store/purchase`, `POST /users/profile/avatar`, `POST /users/mock/start`, `POST /users/mock/submit`, `POST /users/save-memory`, `GET /users/leaderboard`, `POST /users/update-streak` |
| Battle | `POST /users/battle/matchmake`, `GET /users/battle/{battle_id}`, `POST /users/battle/{battle_id}/answer`, `POST /users/battle/{battle_id}/advance`, `POST /users/battle/{battle_id}/leave` |
| Assessment | `POST /users/assessment/start`, `POST /users/assessment/submit`, `GET /users/assessment/history` |
| Notifications | `GET /users/notifications`, `POST /users/notifications/{id}/read`, `GET`+`PUT /users/notification-preferences` |
| Ops | `GET /health`, `GET /ready`, `GET /metrics` (operator) |
| Admin | `GET /admin/overview`, `GET /admin/questions/review`, `POST /admin/questions/import` (roz 100), `POST /admin/questions/{id}/approve\|reject\|undo`, `POST /admin/questions/bulk-review`, `GET /admin/users` (admin claim / allowlist) |
| Auth | `POST /auth/logout` (revokes own refresh tokens server-side) |

The old client-asserted `POST /users/mock-claim` is retired: it
returns `410` and awards nothing. Use the mock start/submit flow.

## Known limitations

- **Bank 762 served sawal hai** (har syllabus unit ke kam se kam 3); full
  75-question paper ke liye mock bank se sample karta hai, aur
  roz ke import se bank badhta hai.
- **RAG/textbook search is off by default**: the FAISS index and its
  heavy dependencies (`langchain`, `faiss-cpu`, …) are not in this
  repo/`requirements.txt`, so mentor/RAG endpoints run without
  textbook context and say so in logs (`ncert_grounded: false`).
  `build_brain.py` can build an index from PDFs you supply in
  `knowledge_base/`, with those packages installed separately.
- **Rate limiting is per-instance unless `REDIS_URL` is set.**
  Provisioning Redis is a deployment step; with multiple instances
  and no Redis, each instance enforces its own budget.
- **Battles need a real second player** (no bot, no rating);
  waiting rooms expire after 60 seconds.
- **Answer lookup:** mock/assessment/battle start responses never
  send the answer key and scoring/coins are server-decided, but
  the same 762 served questions ship with answers in the frontend bundle
  for client-scored practice/offline modes, so answers can be
  looked up there. Practice/offline award no coins or rewards, so
  the lookup cannot earn anything by itself; a server-only
  question set closes the lookup entirely (future work).
- **Pillow CVE-2026-137940** has no fixed release yet; CI
  `pip-audit` blocks on everything else and names this single
  exception. Bump the pin and drop the exception when a fix ships.
- `generate_questions.py` is an optional owner-run script that
  generates questions into Firestore using Groq; it is not part of
  the API server and nothing runs it automatically.

## License

MIT — see [LICENSE](LICENSE). JEE and NTA trademarks belong to the
National Testing Agency (NTA).
