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

Set every variable from `.env.example`. Production essentials:

- `APP_ENV=production` (tightens startup validation: https CORS
  origins only, no localhost, no wildcard — the app refuses to
  start otherwise).
- `FIREBASE_SERVICE_ACCOUNT_JSON` (secret store only, see §1).
- `GEMINI_API_KEY`, optionally `GROQ_API_KEY`.
- `ALLOWED_ORIGINS=https://<your-frontend-domain>` (explicit
  origins, comma-separated; `*` is ignored/rejected).
- `LOG_LEVEL=INFO` (raise to `WARNING` if log volume costs bite;
  every line carries the request id, see README "Observability").
- Rate-limit / upload / timeout variables only if you are changing
  the defaults documented in `.env.example`.

Startup validates the environment and fails fast with variable
**names** (never values) if something is wrong — a crash loop on
first deploy usually means this list, read the logs.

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
`/api/v1/health`) or `uvicorn main:app` on your platform.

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
