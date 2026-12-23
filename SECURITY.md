# Security Policy — JEE Solver Backend

## Reporting a vulnerability

Please report security issues **privately**, not as a public issue:

- Preferred: GitHub **private vulnerability reporting** for this
  repository (Security tab → "Report a vulnerability"). If that
  option is not visible, the repository owner has not enabled it
  yet — in that case, contact the owner through the GitHub profile
  that owns this repo and ask for a private channel, without
  posting exploit details publicly.

Include what you found, where (route/file), and how to reproduce
it. Please do not access, modify or exfiltrate other students'
data while testing, and do not run denial-of-service or
quota-exhaustion tests against the live AI endpoints.

There is no bug-bounty programme and no guaranteed response time;
reports are handled on a best-effort basis. Coordinated disclosure
is appreciated: give the owner a reasonable chance to fix before
publishing details.

## What this API does to stay safe (summary)

- Every route except `GET /` and `GET /api/v1/health` requires a
  verified Firebase ID token; the uid always comes from the token
  and a mismatched uid in a request is rejected (403).
- Credentials come from environment/secret store only. The app
  fails closed at startup if Firebase credentials are missing or
  invalid, and never loads a credential file from inside the repo.
- Coins, mock/assessment/battle scores and store unlocks are
  server-decided and idempotent; client-sent amounts are ignored.
- Per-user rate limits on AI routes (weighted), writes and
  expensive reads; image uploads are size/pixel capped and
  verified as real images; request bodies are capped.
- CORS is an explicit origin allowlist (wildcard ignored; in
  production, https origins only). Internal errors are logged
  server-side with a request id and returned to clients as generic
  messages. Interactive API docs are disabled.
- Firestore security rules live in `firestore.rules` (default
  deny, owner-only data, economy fields backend-only). They only
  protect production once the owner deploys them — see
  [DEPLOYMENT.md](DEPLOYMENT.md).
- CI runs the test suite with a coverage floor, `pip-audit` on
  runtime + dev requirements, a Docker build + fail-closed smoke
  test, and CodeQL; Dependabot proposes updates weekly.

## Known limitations (honest list)

- Pillow currently has a known vulnerability
  (CVE-2026-137940) with no fixed release available; CI audits
  everything else blocking and names this single exception. It
  will be bumped as soon as a fix ships.
- Rate limiting is per-instance unless `REDIS_URL` is set;
  multi-instance deployments must provision Redis.
- Textbook RAG is off unless the owner builds and mounts a FAISS
  index they trust (loading it involves pickle deserialisation —
  only ever load an index you built yourself).
