# JEE Solver backend — FastAPI production image (P2, 2026-12-23;
# P3 re-audit: layer-size fixes below).
# Multi-stage: dependencies are installed into a venv in the builder
# and only that venv + application code reach the runtime image,
# which runs as an unprivileged user.
# Base image is tag-pinned (python:3.12-slim) and Dependabot's docker
# ecosystem proposes bumps; digest-pinning is stronger but a digest
# must be taken from a real pull — Docker is unavailable in the dev
# environment where this was prepared, so no digest is guessed here.
# The CI docker job builds, smoke-tests (fail-closed) and prints the
# image size on every change; that is the first real proof.
#
# NO credentials are baked into this image (and .dockerignore keeps
# .env / serviceAccountKey.json out of the build context). Supply
# configuration at RUN time only, e.g.:
#   docker run --rm -p 8000:8000 \
#     -e APP_ENV=production \
#     -e FIREBASE_SERVICE_ACCOUNT_JSON='<service-account JSON>' \
#     -e NVIDIA_API_KEY=... -e GROQ_API_KEY=... \
#     -e ALLOWED_ORIGINS=https://app.example.com \
#     -e REDIS_URL=rediss://<redis-host>:6379/0 \
#     jee-solver-backend
# (or --env-file with a file that lives outside the repo/image;
# see .env.example for every variable. The app fails closed at
# startup if Firebase credentials are missing/invalid.)
#
# knowledge_base PDFs (~89 MB, Git LFS) are deliberately NOT in the
# image. If a deployment needs them on disk, mount them:
#   -v /host/knowledge_base:/app/knowledge_base:ro
#
# One uvicorn worker by default: without REDIS_URL the LLM rate
# limiter is in-process memory, so extra workers/instances would
# each enforce their own limit. With REDIS_URL set (shared store,
# P2) workers/instances may be raised — the budget stays shared.

# ---- Stage 1: build the virtualenv ----
FROM python:3.13-slim AS builder
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt ./
# No `pip install --upgrade pip`: an unpinned self-upgrade makes the
# image non-reproducible. The base image's pip installs the pinned
# requirements; base updates arrive via Dependabot docker PRs.
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install -r requirements.txt

# ---- Stage 2: runtime ----
FROM python:3.13-slim AS runner
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PORT=8000
WORKDIR /app

# Create the unprivileged user first, then COPY --chown: a later
# `chown -R /app` would rewrite the whole venv + code into a second
# layer, roughly doubling their size in the final image.
RUN groupadd --system app \
    && useradd --system --gid app --home /app app \
    && mkdir -p /app/knowledge_base \
    && chown app:app /app /app/knowledge_base
COPY --chown=app:app --from=builder /opt/venv /opt/venv
# Application code only: tests, CI config, Firestore rules and the
# knowledge_base PDFs stay out (see .dockerignore).
COPY --chown=app:app main.py ./
COPY --chown=app:app app ./app
USER app

EXPOSE 8000
# /api/v1/health is a public route (main.py); urllib avoids needing curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/api/v1/health', timeout=4)" || exit 1

# Shell form only to expand $PORT (platforms like Cloud Run/Render
# inject it); exec keeps uvicorn as PID 1 for clean SIGTERM handling.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-server-header"]
