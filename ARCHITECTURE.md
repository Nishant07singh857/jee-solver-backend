# Architecture — JEE Solver Backend

This document describes the system as the code in this repository
actually implements it today (verified against the source, not the
roadmap). The frontend lives in the separate `jee-solver-frontend`
repository and has its own `ARCHITECTURE.md`; this file covers the
whole system from the backend's side because the backend is where
trust decisions are made.

## The system in five boxes

```
┌────────────────────┐   HTTPS + Firebase ID token   ┌────────────────────┐
│ 1. Browser (PWA)   │ ─────────────────────────────▶│ 2. FastAPI backend │
│ Next.js frontend   │   AI, coins, scores, store    │ this repo, 1 worker│
│ (separate repo)    │◀───────────────────────────── │ uvicorn, Docker    │
└─────────┬──────────┘        JSON, no answer keys   └──┬───────┬──────┬──┘
          │ Firebase client SDK                        │       │      │
          │ (Auth + own-data Firestore)                │       │      │
          ▼                                            ▼       ▼      ▼
┌────────────────────┐                     ┌────────────┐ ┌────────┐ ┌─────────┐
│ 3. Firebase        │◀── Admin SDK ───────│ 3. (same)  │ │4. AI   │ │5. Redis │
│ Auth + Firestore   │   (bypasses rules)  │ Firestore  │ │Nemotron│ │optional │
│ rules = client     │                     │            │ │Groq    │ │rate-    │
│ boundary           │                     └────────────┘ │fallback│ │limit    │
└────────────────────┘                                    └────────┘ └─────────┘
```

1. **Browser / PWA** — renders everything, holds no authority. It
   can read/write only its own non-economy Firestore data (enforced
   by `firestore.rules`), and calls this API for anything that
   decides coins, scores or AI answers.
2. **FastAPI backend (this repo)** — the only trusted compute. It
   verifies the Firebase ID token on every route except `/`,
   `/api/v1/health` and `/api/v1/ready`, derives the uid from the
   token (never from the request body), enforces per-user rate
   limits, validates uploads, and is the sole writer of coin
   balances, attempt scores, battle outcomes and store unlocks.
3. **Firebase Auth + Firestore** — identity and the only database.
   There is no SQL database, no ORM and no migration framework;
   collections are documents (see "Data model"). The backend uses
   the Admin SDK, which bypasses security rules, so backend code
   must do its own ownership checks — and does (uid from token,
   mismatched uid in a request is rejected).
4. **AI providers** — NVIDIA Nemotron 3.5 Super VL 120B (main,
   text + photo/vision) with Groq as fast backup, both over plain
   HTTPS behind the one provider layer `app/core/ai_client.py`,
   for JARVIS mentor replies and photo scanning only; AI generation routes are closed (410), questions load from the reviewed database bank. Free
   tiers only; no provider SDK is installed.
   AI output is untrusted input: it is sanitised before storage
   (`app/core/ai_memory.py`) and before rendering (frontend
   DOMPurify).
5. **Redis (optional)** — shared rate-limit counters so the per-user
   AI/write/read budgets stay correct across instances. Without
   `REDIS_URL` the limiter is in-process memory, which is correct
   for exactly one worker/instance and silently multiplies the
   budget by the instance count beyond that. If Redis is configured
   but unreachable, the limiter falls back to per-instance memory
   and logs loudly rather than failing open or 500-ing every call
   (`app/core/rate_limit.py`).

Deliberately absent: no payment provider (coins are earned, never
bought — there is no checkout, webhook or billing code), no email
sender (Firebase Auth handles its own verification/reset mail), no
background worker or queue (every job is done inside the request),
no object storage (uploaded photos are processed in memory and
discarded; nothing is persisted — see DEPLOYMENT.md runbooks), and
no shared cache layer beyond rate-limit counters and the
in-process leaderboard TTL cache (`app/core/cache.py`).

## Data flow (the paths that matter)

**Login → session.** Browser signs in with Firebase Auth, gets an ID
token, sends it as `Authorization: Bearer …`. `app/core/auth.py`
verifies it with the Admin SDK. `POST /api/v1/users/session/sync`
merges any legacy coin balance (`users/{uid}.stats.jeeCoins`) into
the current top-level `jeeCoins` exactly once.

**AI doubt / photo solve.** Browser → API (token, rate-limit budget
charged by weight: heavy vision/generation routes cost
`LLM_RATE_LIMIT_HEAVY_WEIGHT`, default 4, of a 20-units-per-600s
budget) → upload validated as a real image, size/pixel capped,
EXIF stripped → Nemotron call (Groq backup on failure) with
one overall timeout (`AI_TIMEOUT_SECONDS`, default 25, hard cap 25) → answer JSON back. The photo itself is never stored.

**Server-scored mock / assessment / battle.** `start` creates an
attempt document server-side and returns questions **without** the
answer key. `submit`/`answer` score against server-held keys
(mock +4/−1/0, assessment diagnostic with no coins, battle
speed-scaled points with a 30s server deadline per question),
write the result once (idempotent: a repeat submit does not pay
twice), and award coins in the same flow (`coinAwards` documents
make each award auditable and once-only). Battle answer keys live
in `battlePrivate`, which client rules deny entirely; clients read
only the public `battles` document.

**Store.** `GET /api/v1/users/store/catalog` is the source of truth
for prices/availability/unlocks; `POST …/store/purchase` checks the
server balance and deducts server-side. Only working avatar unlocks are listed; the old `premium_rag` /
`hard_mock` coming-soon items are removed from the catalog.

**Analytics.** `/progress/*` and `/ml/*` aggregate the student's own
`quizResults` / `userProgress` records at request time (plain
Python, `app/services/analytics_service.py`). No trained model, no
predicted rank: a student with no data gets `has_data: false` and
`accuracy: null`, never fabricated numbers.

## Data model (Firestore collections)

| Collection | Written by | Read by client? | Purpose |
|---|---|---|---|
| `users/{uid}` | client (profile fields, allowlisted) + backend (coins, unlocks, streak) | own doc only | profile + economy state |
| `quizResults` | backend only (quiz-submit from server scoring; offline-result re-scored from the server bank) | own docs only | practice history; clients cannot create (forge-proof) |
| `mistakeBank` | client, owner-checked by rules (deterministic `{uid}_{questionId}` dedupe id) | own docs only | revision mistakes |
| `userBookmarks/{uid}` | client + backend, one canonical details-object shape (legacy `true`/`false` values still read) | own doc only | bookmarks |
| `userProgress` | backend (attempt counters) + client (revision/bookmark flags only; counters immutable in rules) | own docs only | per-topic progress |
| `questions` | backend (admin import, roz 100 tak; `generate_questions.py` retired) | never — docs carry answer keys | shared pool; AI rows quarantined `pending_review` until owner approval |
| `battles/{id}` | backend only | participants, read-only | public battle state |
| `battlePrivate/{id}` | backend only | never | battle answer keys |
| `mockAttempts`, `assessmentAttempts` | backend only | never | attempts + server-held keys/scores |
| `coinAwards` | backend only | never | once-only coin award ledger |
| `storePurchases` | backend only | never | purchase ledger/receipts |
| `matchmakingClaims`, `assessmentClaims`, `mockClaims` | backend only | never | per-user active-slot claims (concurrency) |
| `quizSessions`, `progressRecords` | backend only | never | quiz sessions + server-verified progress |
| `notifications` | backend only | never (own records via backend API only) | in-app notifications + email/push outbox |

TTL cleanup uses `cleanupExpiresAt` only (set while a session/attempt/battle is in-flight, nulled when submitted/finished; `battlePrivate` shares the battle's cleanup time) -- never put a TTL policy on `expiresAt` for those collections (DEPLOYMENT.md section 5).

Rules summary (`firestore.rules`): default deny at the bottom,
owner-only access for student data, economy/score fields writable
only via this backend, server-only collections explicitly denied to
clients. **The rules file protects nothing until the owner deploys
it** — see DEPLOYMENT.md §2.

## What breaks first at 10× traffic

In the order it will actually hurt, based on the code as-is:

1. **AI provider quota and cost, not our servers.** Every doubt,
   quiz and photo is a Nemotron/Groq call. Per-user budgets cap abuse, but
   total spend/quota scales linearly with active students. First
   symptom: provider 429s and a bill, while CPU is idle. Mitigation
   order: raise provider quota, cache repeated explanations, then
   consider a cheaper model tier for light routes. (Groq backup
   covers text and, via its vision model, photo routes too.)
2. **The single uvicorn worker.** The Dockerfile runs `--workers 1`
   on purpose (in-memory rate limiting). Many endpoints are plain
   `def` handlers doing blocking Firestore/AI calls in FastAPI's
   threadpool, so one worker saturates on threadpool + long AI
   waits (up to the 25s AI timeout) before it saturates on CPU.
   Fix is known and gated: set `REDIS_URL`, then raise
   workers/instances (DEPLOYMENT.md §4 and the scaling runbook).
3. **Firestore read amplification in analytics/leaderboard.**
   Progress and leaderboard aggregate by streaming documents at
   request time (`users.py` leaderboard streams the users
   collection; analytics streams the student's history). Fine at
   hundreds of students, the first real database cost at tens of
   thousands. Next step when it bites: pre-aggregated counters /
   a leaderboard snapshot document, updated on write.
4. **Battle matchmaking contention.** Matchmaking pairs waiting
   players through Firestore documents with a 60s waiting expiry;
   at high concurrency this becomes a hot-document/transaction-retry
   problem. It degrades as "no opponent found", not as data loss,
   because scoring/awards are transactional and idempotent.
5. **Image uploads in memory.** Bodies are buffered up to the cap
   (default 12 MB overall, JSON capped at 256 KB) in
   `SecurityMiddleware`. A burst of photo-solves is a memory
   problem before it is a bandwidth problem; the caps bound it,
   instance memory sizing is the knob.

What does **not** break first: the frontend (static-ish Next.js,
CDN-cacheable), Firestore itself (managed, scales past this app's
needs), and correctness of coins (idempotent awards hold under
retries).

## Why each tool is here

| Tool | Why this one |
|---|---|
| FastAPI + Pydantic | Typed request validation and dependency injection for auth/rate-limit per route; the API is JSON-only, docs UI deliberately disabled. |
| Uvicorn (1 worker) | ASGI server; worker count is a rate-limit correctness decision, not a performance default (see above). |
| Firebase Auth | Students already sign in with it from the browser; the backend only verifies ID tokens, so no password handling exists here at all. |
| Firestore (Admin SDK) | The frontend already reads/writes student data there directly under rules; one database, no sync layer. Admin SDK bypasses rules, hence server-side ownership checks. |
| NVIDIA Nemotron VL (HTTPS) | Main model: multimodal photo scanning + JARVIS Hinglish mentor (AI nowhere else); isolated behind `app/core/ai_client.py`. Free tier. |
| Groq (HTTPS) | Fast backup when Nemotron fails/times out, including a vision model for photo routes. Free tier. |
| Redis (optional) | Only job: shared rate-limit counters across instances. Optional so single-instance deploys stay dependency-free. |
| Pillow | Verifies uploads are real images, enforces pixel caps, strips EXIF before anything reaches a model. (Known CVE with no fix yet — SECURITY.md.) |
| Sentry (optional, env-gated) | Error tracking that is fully off — SDK not even imported — until `SENTRY_DSN` is set; PII scrubbed when on. |
| Docker (non-root, multi-stage) | Same image in CI smoke test and production; config is runtime env only, no credential ever baked in. |
| FAISS RAG (off by default) | Textbook grounding exists in code (`app/core/rag.py`, `build_brain.py`) but the heavy deps and index are deliberately not shipped; loading an index is pickle deserialisation, so only an owner-built index may be mounted. |

## Folder structure

```
main.py                  App assembly: logging+request-id, env validation,
                         security headers/body cap, error shaping, routers,
                         /health (liveness) and /ready (readiness).
app/api/v1/endpoints/    One router per feature area: questions
                         (database quiz), solutions + rag_features
                         (photo scanning; generation routes closed
                         410), mentor (JARVIS), examiner (closed 410),
                         progress, ml (analytics), users (coins/store/
                         battle/mock/streak/leaderboard), assessment,
                         notifications, admin (import/review).
app/core/                Cross-cutting: auth (token verify), firebase_init
                         (env-only credentials, fail-closed), env_validation
                         (startup checks), rate_limit, upload_validation,
                         ai_client (Nemotron/Groq provider layer),
                         ai_memory
                         (prompt-injection-safe memory), rag, error_tracking.
app/services/            analytics_service (real-data aggregation),
                         battle_service (matchmaking/scoring),
                         mock_bank (question bank loader),
                         coin_migration (legacy balance merge),
                         notification_service (in-app + outbox).
app/data/                mock_question_bank.json — the 162-served-question bank (165 rows)
                         (Physics 13, Chemistry 8, Maths 8) shared by
                         mock/assessment/battle.
tests/                   pytest suite; Firebase/Nemotron/Groq/Redis all
                         mocked — no real service is ever called.
scripts/                 Owner-run tools: daily question import,
                         database dedupe (dry-run first), legacy coin
                         backfill, secret scan, admin claim, load test.
knowledge_base/          Textbook PDFs for optional RAG (~89 MB in Git
                         history, LFS for new commits); not in the image.
firestore.rules          Client security boundary (owner deploys it).
Dockerfile               Production image; see its header for the contract.
.github/workflows/       CI (tests+coverage floor, pip-audit, Docker
                         smoke) and CodeQL; dependabot.yml for updates.
```

## Invariants worth not breaking

- The client never decides a coin amount, a score, or an unlock.
- Answer keys for server-scored modes never leave the server.
- Credentials come from the environment/secret store only; the app
  fails closed without them and never loads a key file from the repo.
- Internal errors are logged with a request id and returned generic.
- Anything the model produced is untrusted input on the way back in.
