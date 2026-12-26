# Contributing — JEE Solver Backend

Thanks for helping. This repo is the FastAPI API; the web app lives
in the separate `jee-solver-frontend` repository.

## Setup

Prerequisites: Python 3.12 (CI and the Docker image use 3.12), a
Firebase project (Firestore + Auth), and API keys for NVIDIA Nemotron (and
optionally Groq). Redis is optional locally.

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env            # then fill in your own values
uvicorn main:app --reload --port 8000
```

`GET http://localhost:8000/api/v1/health` should return
`{"status": "ok", ...}`. Interactive docs are intentionally
disabled. Environment variables are documented in the README and
`.env.example`.

**Never commit a Firebase service-account key file** or any real
credential. Credentials come from env/secret store only, and the
app fails closed at startup without them. `.gitignore` blocks the
known shapes, but that is a safety net, not a licence. Enable
the secret-scan pre-commit hook once per clone:

```bash
git config core.hooksPath .githooks
```

The same scan runs in the test suite (`tests/test_no_secrets.py`),
so CI catches what the hook misses.

## Before you open a PR

CI (`.github/workflows/ci.yml`) runs these gates; run them locally
first so the PR is green the first time:

```bash
python -m pytest -q    # all tests mock Firebase/Nemotron/Groq/Redis
pip-audit -r requirements.txt -r requirements-dev.txt \
  --ignore-vuln CVE-2026-137940   # Pillow: no fixed release yet
```

Coverage is reported in CI with a floor that ratchets up; do not
lower it to make a run pass. New endpoints need tests (auth,
ownership/uid checks, and the happy path at minimum).

The Docker job also builds the production image and checks it fails
closed without credentials. If you have Docker locally:

```bash
docker build -t jee-solver-backend .
docker run --rm jee-solver-backend   # must exit: credentials missing
```

## Ground rules

- **The server decides coins and scores.** Client-sent amounts,
  scores and outcomes are ignored or verified against server-side
  documents. Every award is idempotent.
- **uid comes from the verified ID token**, never from the request
  body/path. A mismatched uid in a request is a 403.
- **Errors are generic to clients**; details go to server logs
  (with the request id). Never return exception text.
- **No fabricated analytics.** No data means an explicit empty
  state (`has_data: false`, `null`), never invented zeros, ranks
  or percentiles.
- **Rate limits:** AI routes, writes and expensive reads are
  budgeted per user; new expensive routes must join a budget.
- Keep changes scoped: one PR, one concern.

## Dependencies

Runtime deps are exact-pinned direct dependencies in
`requirements.txt` (with a comment for anything deliberately
absent); test/CI tools are pinned in `requirements-dev.txt`.
Dependabot opens weekly grouped minor/patch PRs and individual
major PRs (`.github/dependabot.yml`). GitHub Actions in workflows
are pinned to full commit SHAs with the release in a comment —
keep that style; Dependabot updates the pins.

## Reporting bugs / security issues

Functional bugs: open a GitHub issue with steps to reproduce.
Security vulnerabilities: see [SECURITY.md](SECURITY.md) — do not
open a public issue for those.
