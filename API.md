# JEE Solver API reference

Verified against the code (`main.py` + `app/api/v1/endpoints/*.py`)
on 2026-12-23. Interactive OpenAPI/Swagger is **disabled in every
environment** (`docs_url=None, redoc_url=None, openapi_url=None` in
`main.py`): `/docs`, `/redoc` and `/openapi.json` answer 404. This
file is the API contract; a test
(`tests/test_guide_platform.py::test_api_md_covers_every_live_route`)
fails if a live route is missing from it.

## Conventions

- **Base**: all routes below are absolute paths. JSON in/out unless
  noted (image uploads are `multipart/form-data`).
- **Auth**: every route except `GET /`, `GET /api/v1/health`,
  `GET /api/v1/ready` (aliases `GET /health`, `GET /ready`) requires `Authorization: Bearer <Firebase ID
  token>`. The uid always comes from the verified token. A
  body/query/path `uid`/`user_id` that differs from the token uid is
  a hard **403**; omitting it is fine.
- **Rate-limit buckets** (per user; 429 + `Retry-After` header when
  exceeded; Redis-shared when `REDIS_URL` is set, else per-instance):
  - `llm` — 20 units / 600s (`LLM_RATE_LIMIT_*`); heavy AI routes
    cost 4 units (`LLM_RATE_LIMIT_HEAVY_WEIGHT`).
  - `write` — 120 / 60s (`WRITE_RATE_LIMIT_*`).
  - `read` — 300 / 60s (`READ_RATE_LIMIT_*`).
  - Public routes (`/`, health, ready) need no token for
    load-balancer probes; deep ready (`HEALTH_DEEP_CHECK=true`) is
    result-cached (`READY_CACHE_SECONDS`, default 30) and per-IP
    limited (60/min).
- **Errors**: one envelope everywhere —
  `{"detail": ..., "code": ..., "requestId": ...}`.
  `detail` is a human-readable string, except 422 validation errors
  where it keeps FastAPI's list of `{loc, msg, type}` entries.
  `code` is stable/machine-readable (`bad_request`, `unauthorized`,
  `forbidden`, `not_found`, `method_not_allowed`, `conflict`,
  `gone`, `payload_too_large`, `validation_error`, `rate_limited`,
  `internal_error`, `bad_gateway`, `service_unavailable`,
  `gateway_timeout`). `requestId` matches the `X-Request-ID`
  response header. 5xx `detail` is always the generic
  "Internal server error. Please try again later." — internal
  exception text is logged server-side only. The retired
  `POST /api/v1/users/mock-claim` uses the same envelope
  (`{detail, code: "mock_claim_retired", requestId}`).
- **Body caps**: JSON bodies ≤ 256 KB, any body ≤ 12 MB
  (`MAX_REQUEST_BODY_BYTES`) → 413. Image uploads are additionally
  type/size/pixel validated → 400/413.
- **Caching**: authenticated responses are `Cache-Control: no-store`
  except `GET /api/v1/questions/topics`
  (`private, max-age=3600`, static syllabus). The leaderboard's raw
  rows are cached in-process for `LEADERBOARD_CACHE_TTL_SECONDS`
  (default 30s, 0 = off); per-caller fields are never cached.
- **Pagination/limits**: list-shaped responses are bounded —
  leaderboard `limit` 1–100 (default 20), notifications `limit`
  1–50 (default 20), assessment history capped server-side,
  analytics reads capped at 1000 docs/collection (quizResults
  newest first), battle matchmake scans the oldest 50 waiting
  rooms (expiring stale ones and rescanning). Notifications use
  cursor pagination (`cursor`/`nextCursor`); other lists are
  top-N/recent-N by design.
- Optional fields marked `?`; string length caps are enforced by
  pydantic (violations → 422).

## Public / operations

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| GET | `/` | none | — | — | `{message}` | — |
AI provider failures are honest and clean on every AI route:
missing/invalid `NVIDIA_API_KEY`/`GROQ_API_KEY` -> `503`
`"AI service is not configured right now. Please try again later."`;
quota/provider/network failure -> `502`
`"AI service is unavailable right now. Please try again later."`.
Raw provider text never reaches the client (sanitised server log
only) and no answer is fabricated.

| GET | `/api/v1/health` | none | — | — | `{status:"ok", message}` liveness, no external calls | — |
| GET | `/health` | none | — | — | alias of `/api/v1/health` (platform probe default) | — |
| GET | `/ready` | none | — | — | alias of `/api/v1/ready` | 503 when a deep check fails |
| GET | `/api/v1/ready` | none | — | — | `{status:"ready", checks:{config:"ok"}}`; with `HEALTH_DEEP_CHECK=true` also firestore/redis/aiKeyConfigured check names only | 503 `{status:"not_ready", checks}` when a deep check fails |
| GET | `/api/v1/metrics` | token (operator) | read | — | `{status:"ok", metrics:{requests, byStatusClass, byMethod, rateLimited, meanLatencyMs, p95LatencyMs, uptimeSeconds, cache:{entries,hits,misses}}}` aggregate-only, per-instance; requires an `admin` claim or uid in `ADMIN_ALLOWED_UIDS`/`METRICS_ALLOWED_UIDS` (the shared admin gate) | 401, 403 not operator, 429 |
| POST | `/api/v1/auth/logout` | token | write | — | `{success:true, revoked:true}` — revokes the caller's Firebase refresh tokens server-side, so every ID token issued before now (all devices) stops verifying immediately (`check_revoked` is on). Call this **before** client `signOut`, while the token still verifies | 401, 429, 503 revocation failed (never claims success it did not achieve) |

## Admin panel (`/api/v1/admin`, operator-only)

One shared gate for every route below and for `/api/v1/metrics`:
the verified token carries the `admin` custom claim exactly `true`
(set only by the owner via `scripts/set_admin_claim.py`, never by a
client), or the token uid is listed in `ADMIN_ALLOWED_UIDS` or
`METRICS_ALLOWED_UIDS` (comma-separated env). No token → 401,
signed-in student → 403. There is no admin UI in the frontend yet;
this is the API an admin panel drives. Grant/remove the claim with:

```bash
python scripts/set_admin_claim.py --email owner@example.com
python scripts/set_admin_claim.py --uid <firebase-uid> --remove
# add --revoke-sessions to force re-login so it applies immediately;
# otherwise it lands on the user's next token refresh (~1h max)
```

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| GET | `/api/v1/admin/overview` | token (admin) | read | — | `{success, counts:{users, questions, questionsPendingReview, quizResults, battles, mockAttempts, assessmentAttempts, notifications}, unavailable:[keys whose count could not be read — omitted from counts, never faked], generatedAtEpoch}` real Firestore counts (count aggregation) | 401, 403 not admin, 429, 503 Firestore unavailable |
| GET | `/api/v1/admin/questions/review` | token (admin) | read | query `limit?=50 (1–100)`, `cursor?` (last id of previous page) | `{success, questions:[{id,subject,topic,difficulty,question,options,answer_index,correctAnswer,hint,explanation,source,reviewStatus,generatedAtEpoch,createdAt}], count, limit, nextCursor}` — quarantined pool (`reviewStatus="pending_review"`), answer key included for the reviewer | 400 bad cursor, 401, 403, 422, 429, 503 |
| POST | `/api/v1/admin/questions/{question_id}/approve` | token (admin) | write | path question id | `{success, id, reviewStatus:"approved", previousReviewStatus, alreadyInStatus, reviewedBy, reviewedAtEpoch, reviewReason}` — approval gate: syllabus topic, 4 distinct options, valid answer key and non-empty explanation required, else 422 and nothing flips | 401, 403, 404, 422 not approvable, 429, 503 |
| POST | `/api/v1/admin/questions/{question_id}/reject` | token (admin) | write | path question id, optional JSON `{reason?}` (<=500 chars) | same shape with `reviewStatus:"rejected"` + `reviewReason` — reason saved server-side with the audit stamp (M-14); row stays quarantined, never served | 401, 403, 404, 422, 429, 503 |
| POST | `/api/v1/admin/questions/{question_id}/undo` | token (admin) | write | path question id | same shape with `reviewStatus:"pending_review"` — undoes approve/reject, clears `reviewReason`, stamps `reviewUndoneBy`/`reviewUndoneAt`/`reviewUndoneAtEpoch`; idempotent when already pending | 401, 403, 404, 429, 503 |
| POST | `/api/v1/admin/questions/bulk-review` | token (admin) | write | `{questionIds[1–100], decision: approved\|rejected\|pending_review, reason?≤500}` | `{success, decision, reviewed, failed, results:[{id,success,reviewStatus?,alreadyInStatus?,statusCode?,detail?}]}` — roz ke 100 ek call mein, per-id honest result, same validation/audit as single review | 401, 403, 422, 429 |
| POST | `/api/v1/admin/questions/import` | token (admin) | write | `{questions[1–100]:[{subject,topic,question,options[4],answer_index\|correctAnswer,hint?,explanation (required),difficulty?}], source?}` | `{success, received, imported, duplicates, invalid:[{index,reason}], reviewStatus:"pending_review"}` — daily intake, validated + deduped, quarantined until approved; no question without answer + solution | 401, 403, 422, 429, 503 |
| GET | `/api/v1/admin/users` | token (admin) | read | query `limit?=50 (1–100)`, `offset?=0 (0–5000)` | `{success, users:[{uid,displayName,email\|null,jeeCoins,streak,createdAt}], count, limit, offset, hasMore}` — non-sensitive projection only (no memory/unlocks/preferences); email/createdAt are `null` when the user doc does not carry them | 401, 403, 422, 429, 503 |

## Questions (database bank; AI generation closed) (`/api/v1/questions`)

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| GET | `/api/v1/questions/topics` | token | read | query `subject` ∈ Physics/Chemistry/Maths | `{subject, topics:[...]}`; `Cache-Control: private, max-age=3600` | 401, 422, 429 |
| POST | `/api/v1/questions/generate-quiz` | token | write | `{subject, mode: quick\|topic\|full\|pyq\|coaching, topic?≤200}` (`pyq` needs topic `pyq_YYYY`; `coaching` accepts legacy topic `coaching_<name>`, ignored) | `{sessionId, subject, mode, total, expiresAtEpoch, questions:[{id,question,options[4],subject,topic,difficulty,hint}], quizTitle, message}` — database only: approved Firestore pool first, built-in reviewed bank top-up, honest partial set; AI generation closed; `coaching` serves a 25-question modal-paper set from the subject database (title `<Subject> - Modal Paper Practice`, no institute claim), `pyq` serves bank rows of that year | 400 invalid topic, 404 none in database, 422, 429, 503 storage unavailable |
| POST | `/api/v1/questions/quiz-check` | token | write | `{sessionId, questionId, selectedIndex}` | `{questionId, selectedIndex, correctIndex, correctAnswer, isCorrect, explanation, hint, alreadyChecked}` — instant practice feedback, first answer locks in the session, quiz-submit scores the locked answer; no progress/coins here | 400 unknown question/bad index, 404 unknown or other user's session, 409 already submitted, 410 expired, 422, 429 |
| POST | `/api/v1/questions/quiz-submit` | token | write | `{sessionId, answers:[{questionId, selectedIndex\|null}]}` | `{sessionId, alreadySubmitted, total, correct, incorrect, unattempted, score, maxScore, accuracy, results:[{questionId,subject,topic,selectedIndex,correctIndex,correctAnswer,isCorrect,hint,explanation}]}` — server-scored, key revealed only now, `userProgress` + server-written `quizResults` updated exactly once (repeat submit returns stored result); clients cannot create quizResults (rules) | 400 duplicate/unknown question/bad index, 404 unknown or other user's session, 410 expired, 422, 429 |
| POST | `/api/v1/questions/offline-result` | token | write | `{attemptId, answers:[{questionId, selectedIndex\|null}] (1-30, built-in bank ids only), timeSpentSeconds?}` | `{alreadyRecorded, total, correct, accuracy, source:"offline"}` — offline/local bank history: server re-scores against its bank and writes `quizResults` exactly once per attemptId (clients cannot create quizResults); no coins, no userProgress counters | 400 unknown/duplicate question/bad index, 409 attempt id reused, 422, 429, 503 storage unavailable |
| POST | `/api/v1/questions/bank-quiz` | token | write | `{subject, year}` (strict int) | Same shape as generate-quiz with `mode:"json"` — built-in bank (`app/data/mock_question_bank.json`, 362 served JEE Main 2026 questions) as a server-side session, **no answer key**; score via quiz-submit. Client cannot supply questions/answers (extra fields 422) | 401, 404 no bank questions for subject+year, 422, 429, 503 |
| POST | `/api/v1/questions/generate-explanation` | token | write | legacy body accepted | always **410** — AI explanation generation closed; reviewed explanations ship with bank questions and show after answering | 410, 422, 429 |
| POST | `/api/v1/questions/record-progress` | token | write | `{questionId≤200, selectedIndex?, isCorrect? (ignored), isBookmarked?=false, subject?, topic?}` | Without `selectedIndex`: bookmark-only, no attempt recorded; bookmarks are stored in `userBookmarks/{uid}` as one canonical details object per questionId (removal deletes the key; legacy `true`/`false` values are still read). With it: server-verified against the question bank, once per (user, question). `{status:"success", message, data:{questionId,isCorrect,isBookmarked,subject,topic,progressRecorded,alreadyRecorded}}` | 400 invalid topic / unverifiable question / bad index / bookmark limit or storage full, 422, 429, 503 storage unavailable |
| POST | `/api/v1/questions/chat` | token | write | legacy body accepted | always **410** — AI doubt chat closed; use JARVIS (`/mentor/ask`) or photo scanning | 410, 422, 429 |

## Image AI

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/solutions/solve-image` | token | llm (heavy) | multipart `file` (image) | `{original_query:"Image Upload", solution}` | 400/413 bad image, 429, 500 AI unavailable (generic detail) |
| POST | `/api/v1/examiner/check-attempt` | token | write | multipart `file` | always **410** — AI examiner closed; photo scanning (`solve-image`/`photo-solve`) remains | 410, 422, 429 |
| POST | `/api/v1/rag/photo-solve` | token | llm (heavy) | multipart `file` (image) | `{success, extracted_question, solution, ncert_grounded, message}` | 400/413, 429, 500 |

## JARVIS mentor & closed RAG generation

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/mentor/ask` | token | llm | `{query 1–2000, uid?}` | `{response}` (Hinglish, markdown stripped) | 403 uid mismatch, 422, 429, 502/503 AI unavailable (generic 5xx detail) |
| POST | `/api/v1/rag/generate-mock-test` | token | write | legacy body accepted | always **410** — AI mock generation closed; mocks load from the reviewed bank database (`/users/mock/start`) | 410, 422, 429 |
| POST | `/api/v1/rag/generate-flashcards` | token | write | legacy body accepted | always **410** — AI flashcards closed; revise from the mistake bank | 410, 422, 429 |

## API-only surfaces (frontend wiring pending)

These endpoints are live, tested and server-verified, but the
current frontend does not call them yet (final-sweep dead-surface
finding). They are retained deliberately — progress/ml now read the
server-written `quizResults`, record-progress verifies built-in
bank ids, generate-explanation/chat return honest errors,
update-coins is the legacy battle-claim path (battle finish already
awards; claim is idempotent), and GET battle is the refresh-recovery
read. Final-sweep decision: these stay API-only for now — the
frontend progress/dashboard/results pages read the same
server-written `quizResults`/`userProgress` from Firestore directly
(owner-read rules), so no feature depends on wiring these; they
remain the tested server surface for future clients. Metrics is
operator-only (403 for students) and the frontend never calls it.

## Progress & performance analytics

Computed from the caller's own `quizResults` (fallback
`userProgress`); no data → explicit empty state (`has_data:false`,
accuracy `null`, never fabricated zeros). `{user_id}` must equal the
token uid.

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| GET | `/api/v1/progress/overall/{user_id}` | token | read | path uid | `{status:"success", data:{has_data,message,source,total_quizzes,total_score,correct_answers,questions_attempted,accuracy,level,...}}` | 403, 429, 503 data unavailable |
| GET | `/api/v1/progress/weekly/{user_id}` | token | read | path uid | `{status:"success", has_data, message, data:[last 7 days]}` | 403, 429, 503 |
| GET | `/api/v1/progress/topic-heatmap/{user_id}` | token | read | path uid | `{status:"success", has_data, message, data:{subject:{topic:{total,correct,accuracy}}}}` | 403, 429, 503 |
| GET | `/api/v1/progress/subject/{user_id}` | token | read | path uid | `{status:"success", data:{Physics\|Chemistry\|Maths: accuracy\|null, subjects:{...counts}, has_data, message}}` | 403, 429, 503 |
| GET | `/api/v1/ml/performance-analysis/{user_id}` | token | read | path uid | `{success:true, data:{has_data,message,performance_metrics:{predicted_score:null,current_level,accuracy,...},weak_areas,learning_insights,rank_prediction:{predicted_rank_range:null,...},recommendations}}` — descriptive stats, no trained model | 403, 429, 503 |
| GET | `/api/v1/ml/recommendations/{user_id}` | token | read | path uid | `{status:"success", has_data, message, weak_areas, data:[recommendations]}` | 403, 429, 503 |

## Users: session, coins, store, avatar, streak, memory

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/users/session/sync` | token | write | `{uid?}` (body optional) | `{success, exists, jeeCoins, unlocked_items, selectedAvatar, streak, battleWins, legacyCoinsMerged}` — server balance; legacy coins merged once | 403, 422, 429, 500 |
| POST | `/api/v1/users/update-coins` | token | write | `{uid?, amount?, reason?="battle"≤32, battleId?≤128}` | `{success, alreadyClaimed, newBalance, amountAwarded, reason, battleId}` — server-defined battle award, once per finished server-scored battle | 400 unknown/mismatched reason or amount, battle not finished/not server-scored; 403 not a participant; 404 battle; 422; 429; 500 |
| GET | `/api/v1/users/store/catalog` | token | read | — | `{success, jeeCoins, unlocked_items, selectedAvatar, items:[{item_id,name,description,price,status:"available",kind,unlocked}]}` — only working avatar unlocks listed; premium_rag/hard_mock removed | 401, 429, 500 |
| POST | `/api/v1/users/store/purchase` | token | write | `{uid?, item_id≤64}` | `{success, alreadyUnlocked, item_id, price, status, newBalance}` | 400 unknown/removed item / insufficient coins, 403, 422, 429, 500 |
| POST | `/api/v1/users/profile/avatar` | token | write | `{uid?, avatar_id?≤64}` | `{success, selectedAvatar, unlocked_items}` | 400 unknown avatar, 403 locked avatar or uid mismatch, 422, 429, 500 |
| POST | `/api/v1/users/update-streak` | token | write | query `uid?≤128` | `{streak, bonus, dailyCoins, newBalance}` (+`message:"Already counted today"` on repeat) | 403, 422, 429, 500 |
| POST | `/api/v1/users/save-memory` | token | write | `{uid?, topic 1–2000 (trimmed to 200 server-side), context?≤4000}` | `{success:true, memory}` — sanitised deterministic merge (no AI call); JARVIS reads it as data | 400, 403, 422, 429, 500 |
| GET | `/api/v1/users/leaderboard` | token | read | query `limit?=20 (1–100)` | `{leaderboard:[{rank,name,coins,streak,battleWins,isCurrentUser}]}` — other uids never returned; raw rows TTL-cached (see Caching) | 401, 422, 429, 500 |

## Users: mock test (server-scored)

Questions are returned without answer keys/hints
(`{id,subject,topic,question,options}` with per-attempt shuffled
options); scoring and coin award happen server-side on submit.

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/users/mock/start` | token | write | `{uid?, difficulty?="standard"\|"advanced"}` (body optional) | `{success, attemptId, difficulty, total, maxScore, durationSeconds, startedAtEpoch, expiresAtEpoch, questions:[...]}` — bank database questions; `advanced` is closed (410, no advanced set) | 403 uid mismatch, 410 advanced closed, 422, 429, 500 |
| POST | `/api/v1/users/mock/submit` | token | write | `{uid?, attemptId, answers:[{questionId, selectedIndex? 0–10, timeSpentSeconds? 0–10800}]≤200}` | `{success, attemptId, alreadySubmitted, total, correct, incorrect, unattempted, score, maxScore, amountAwarded, coinsAwarded, coinAwardEligible, newBalance, mistakesSaved, results:[{questionId,subject,topic,selectedIndex,correctIndex,correctAnswer,isCorrect,hint,explanation,timeSpentSeconds,suggestedReason,mistakeReason}]} — wrong/unattempted questions are saved to the mistake bank in the same transaction` — idempotent on repeat | 400 duplicate/foreign/out-of-range answers, 403, 404 attempt, 410 expired, 422, 429, 500 |
| POST | `/api/v1/users/mock/mistake-reason` | token | write | `{uid?, attemptId, questionId, reason?="concept"\|"calculation"\|"time"\|"silly"\|null}` | `{success, questionId, mistakeReason, inMistakeBank}` — tags a wrong/unattempted question of your submitted attempt; also writes the mistake-bank doc (backfills old attempts) | 400 correct question, 403, 404 attempt/question, 409 not submitted, 422, 429, 500 |
| POST | `/api/v1/users/mock-claim` | token | write | — | always **410** `{detail, code:"mock_claim_retired"}` pointing at mock/start+submit | 401, 429 |

## Users: assessment (diagnostic, no coins)

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/users/assessment/start` | token | write | `{uid?}` (body optional) | `{success, diagnostic:true, coinsAwarded:0, attemptId, resumed, total, maxScore, marksCorrect, marksIncorrect, durationSeconds, startedAtEpoch, expiresAtEpoch, subjects:[{subject,total}], questions:[{id,subject,topic,question,options}]}` — resumes an unexpired in-progress attempt | 403, 422, 429, 500 |
| POST | `/api/v1/users/assessment/submit` | token | write | `{uid?, attemptId, answers:[{questionId, selectedIndex?}]≤100}` | `{success, diagnostic, coinsAwarded:0, attemptId, alreadySubmitted, total, correct, incorrect, unattempted, score, maxScore, accuracy, subjectBreakdown, weakTopics, results, submittedAtEpoch}` — idempotent | 400 duplicate/foreign/out-of-range, 403, 404 attempt, 410 expired, 422, 429, 500 |
| GET | `/api/v1/users/assessment/history` | token | read | — | `{success, lastAssessment\|null, assessmentHistory:[summaries, newest first, capped]}` | 401, 429, 500 |

## Users: battle (server-scored, participant-only)

Battle state shape (matchmake/state/advance/leave):
`{success, battleId, serverNowEpoch, serverScored, status:
waiting\|playing\|finished\|cancelled, player1:{uid,name,score,
answered}, player2|null, questions:[public questions],
currentQuestionIndex, questionStartedAtEpoch,
questionDeadlineEpoch, bothAnsweredAtEpoch, revealedCorrectIndex,
winnerUid, coinsAwarded, createdAtEpoch, waitingExpiresAtEpoch}`.
The answer key lives in the server-only `battlePrivate` collection
and is never returned before both players answer.

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| POST | `/api/v1/users/battle/matchmake` | token | write | `{uid?}` (body optional) | battle state — joins oldest fresh waiting room (bounded scan, stale rooms expired + rescan) or opens one; per-user claim prevents concurrent duplicate rooms; re-call while waiting/playing returns own battle | 403, 422, 429, 500 |
| GET | `/api/v1/users/battle/{battle_id}` | token | read | path battle id | battle state; lazily advances a due battle | 404 missing or not a participant (indistinguishable), 429, 500 |
| POST | `/api/v1/users/battle/{battle_id}/answer` | token | write | `{uid?, questionIndex 0–20, selectedIndex? 0–10 (null = pass)}` | `{success, alreadyAnswered, points\|null, isCorrect\|null, bothAnswered, correctIndex\|null, battle}` — answer locked once per question; points/isCorrect/score stay hidden until both players lock (reveal) | 400 invalid option, 403, 404, 409 not in play / question closed / already locked differently, 410 time up, 422, 429, 500 |
| POST | `/api/v1/users/battle/{battle_id}/advance` | token | write | `{uid?}` (body optional) | battle state after advancing/finishing if due (idempotent) | 403, 404, 422, 429, 500 |
| POST | `/api/v1/users/battle/{battle_id}/leave` | token | write | `{uid?}` (body optional) | battle state — cancels own waiting room or forfeits a playing battle (opponent wins, coins awarded once) | 403, 404, 422, 429, 500 |

## Users: notifications

| Method | Path | Auth | Bucket | Input | Output | Errors |
|---|---|---|---|---|---|---|
| GET | `/api/v1/users/notification-preferences` | token | read | — | `{success, preferences:{emailReminders,pushReminders,weeklyReport}}` | 401, 429, 500 |
| PUT | `/api/v1/users/notification-preferences` | token | write | `{uid?, emailReminders?, pushReminders?, weeklyReport?}` strict booleans, unknown fields rejected; at least one preference required | `{success, preferences:{...}}` | 400 nothing to update, 403, 422, 429, 500 |
| GET | `/api/v1/users/notifications` | token | read | query `limit?=20 (1–50)`, `cursor?` (previous `nextCursor`) | `{success, notifications:[{id,type,title,body,link,read,createdAtEpoch,deliveryStatus,channels}], unreadCount (capped 100), nextCursor}` own only, newest first | 401, 422, 429, 500 |
| POST | `/api/v1/users/notifications/read-all` | token | write | — | `{success, markedRead}` (bounded batch of 100 own unread) | 401, 429, 500 |
| POST | `/api/v1/users/notifications/{notification_id}/read` | token | write | path notification id | `{success, id, read:true, alreadyRead}` | 404 missing or someone else's (indistinguishable), 429, 500 |

## Scaling notes (L21)

- Sync handlers (Firestore/AI provider calls) run in FastAPI's threadpool;
  async image/mentor handlers offload blocking work with
  `run_in_threadpool`. Quiz question-bank enrichment already runs as
  a background task after the response.
- Heavy work still inside the request: AI generation (bounded by
  the llm bucket + timeouts) and analytics aggregation (bounded
  reads). If either outgrows request latency, move it behind a job
  queue/worker (`scripts/notification_worker.py --once` runs the notification
  outbox retry + optional reminder/weekly creators on an operator
  schedule) rather than raising timeouts.
- Rate limits and the leaderboard cache are per-instance without
  `REDIS_URL`; set it before running more than one instance.
