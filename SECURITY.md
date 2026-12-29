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

- Every route except `GET /`, `GET /api/v1/health` and
  `GET /api/v1/ready` (plus their `HEAD` forms) requires a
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
- Secret-leak guards: credential filename patterns in
  `.gitignore`/`.dockerignore` (including the default Firebase
  download name `*firebase-adminsdk*.json`), a stdlib-only
  secret-pattern scan inside the test suite
  (`tests/test_no_secrets.py` + `scripts/check_secrets.py`, exact
  path+rule allowlist for synthetic fixtures only), and
  `.githooks/pre-commit` for staged files. GitHub secret
  scanning + push protection remain owner settings to enable
  and verify (DEPLOYMENT.md sections 1.7 and 6). Admin key
  rotation policy: at least every 90 days and on team changes,
  owner-responsible, in inventory -> new key -> env switch ->
  verify -> revoke order (DEPLOYMENT.md section 1).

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

## OWASP Top 10 (2021) mapping — where this API stands

Short, honest mapping. "Owner" means the control exists in code
but only protects production once the owner completes the
DEPLOYMENT.md step.

| # | Category | State in this codebase |
|---|---|---|
| A01 | Broken access control | Token-derived uid on every route; ownership checks server-side; Firestore rules default-deny with server-only collections. **Owner:** rules must be deployed (DEPLOYMENT §2) or the client-side boundary does not exist. |
| A02 | Cryptographic failures | No passwords handled here (Firebase Auth); credentials env/secret-store only, fail-closed startup; HSTS on https; no credential file loaded from the repo. **Owner:** rotate + revoke the historically committed Admin key in the DEPLOYMENT §1 order (inventory -> new key -> env switch -> verify -> revoke; immediate revoke only on abuse evidence) — until then this row is not closed. |
| A03 | Injection | Pydantic-typed inputs with length caps; Firestore queries are parameterised by the SDK (no string-built queries); AI memory is sanitised at every boundary and passed as a JSON data block with a never-follow instruction, so stored prompt injection cannot steer later answers. FAISS index loading is pickle — owner-built index only. |
| A04 | Insecure design | Economy is server-decided and idempotent (coins/scores/unlocks cannot be client-set); answer keys never leave the server; removed store items cannot be bought. Known design limit: the 462-question served bank also ships in the frontend bundle for practice, so server-scored questions are look-up-able until a server-only set exists. |
| A05 | Security misconfiguration | Startup env validation fails fast (production: https CORS only, no wildcard/localhost); interactive docs/OpenAPI disabled; security headers + no-store on API responses; non-root Docker image; CORS explicit allowlist. **Owner:** set `APP_ENV=production` and real origins. |
| A06 | Vulnerable components | Pinned direct deps; CI `pip-audit` blocking on runtime+dev; CodeQL; Dependabot weekly. One named exception: Pillow CVE-2026-137940 has no fixed release yet. |
| A07 | Auth failures | Firebase ID-token verification on all non-public routes; uid mismatch rejected; demo/fake auth does not exist on the backend. Account recovery/MFA are Firebase Auth's surface, configured by the owner in the console. |
| A08 | Software/data integrity | CI actions pinned by full SHA; Docker image built and smoke-tested in CI; coin awards are once-only ledger documents, so retries/replays cannot double-pay. No auto-update mechanism exists to abuse. |
| A09 | Logging/monitoring failures | Structured logs with request ids, generic client errors, env-gated PII-scrubbed Sentry, `/health` + deep `/ready`. **Owner:** uptime monitor, log retention and Sentry alerts are not set up by code — DEPLOYMENT §9. |
| A10 | SSRF | The API fetches no user-supplied URLs; outbound calls go only to NVIDIA/Groq/Firebase/Redis endpoints from configuration. Uploads are validated as real images with size/pixel caps and EXIF stripped. |
