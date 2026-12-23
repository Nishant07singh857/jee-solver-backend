"""Startup environment validation (P3 re-audit).

Fail fast on misconfiguration instead of discovering it per-request:
a typo'd rate-limit value silently falling back to a default, or a
production deploy still allowing only ``http://localhost:3000`` CORS,
are exactly the failures that otherwise surface as "the app is broken
in prod" hours later.

Rules:
- Error messages name the offending variable, never its value (values
  may be secrets).
- Missing optional AI keys are a warning, not a startup failure: the
  non-AI surface (coins, mock, assessment, progress) must stay up and
  AI endpoints already answer an honest 503.
- ``APP_ENV=production`` tightens CORS checks: explicit https origins
  only, no localhost.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


class EnvConfigError(RuntimeError):
    """Raised at startup when the environment is misconfigured."""


_POSITIVE_INT_VARS = {
    "LLM_RATE_LIMIT_MAX_REQUESTS": 100_000,
    "LLM_RATE_LIMIT_WINDOW_SECONDS": 86_400,
    "LLM_RATE_LIMIT_HEAVY_WEIGHT": 1_000,
    "WRITE_RATE_LIMIT_MAX_REQUESTS": 100_000,
    "WRITE_RATE_LIMIT_WINDOW_SECONDS": 86_400,
    "READ_RATE_LIMIT_MAX_REQUESTS": 100_000,
    "READ_RATE_LIMIT_WINDOW_SECONDS": 86_400,
    "EXPLANATION_RATE_LIMIT_MAX_REQUESTS": 100_000,
    "EXPLANATION_RATE_LIMIT_WINDOW_SECONDS": 86_400,
    "UNAUTH_RATE_LIMIT_MAX_FAILURES": 1_000_000,
    "UNAUTH_RATE_LIMIT_WINDOW_SECONDS": 86_400,
    "UNAUTH_TOKEN_REPLAY_LIMIT": 100_000,
    "MAX_IMAGE_UPLOAD_BYTES": 100 * 1024 * 1024,
    "MAX_IMAGE_PIXELS": 200_000_000,
    "GEMINI_TIMEOUT_SECONDS": 600,
    "MAX_REQUEST_BODY_BYTES": 100 * 1024 * 1024,
}


def _check_positive_int(name: str, maximum: int, errors: list[str]) -> None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} must be a positive integer")
        return
    if value <= 0 or value > maximum:
        errors.append(f"{name} must be between 1 and {maximum}")


def _check_allowed_origins(production: bool, errors: list[str]) -> None:
    raw = os.getenv("ALLOWED_ORIGINS", "http://localhost:3000")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if not origins:
        errors.append("ALLOWED_ORIGINS must list at least one explicit origin")
        return
    for origin in origins:
        if origin == "*":
            # main.get_allowed_origins drops it; in production a wildcard
            # in config is an operator mistake worth failing on.
            if production:
                errors.append(
                    "ALLOWED_ORIGINS must not contain '*' in production; "
                    "list explicit frontend origins"
                )
            continue
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            errors.append(
                "ALLOWED_ORIGINS entries must be origins like "
                "https://app.example.com (scheme + host, no path)"
            )
            return
        if parsed.path or parsed.query or parsed.fragment:
            errors.append(
                "ALLOWED_ORIGINS entries must not contain a path, "
                "query or fragment"
            )
            return
        host = (parsed.hostname or "").lower()
        if production and host in ("localhost", "127.0.0.1", "::1"):
            errors.append(
                "ALLOWED_ORIGINS must not contain localhost in production; "
                "set the real frontend origin"
            )
            return
        if production and parsed.scheme != "https":
            errors.append(
                "ALLOWED_ORIGINS entries must use https in production"
            )
            return


def validate_environment() -> str:
    """Validate env at startup; return the effective APP_ENV.

    Raises EnvConfigError (variable names only, no values) on hard
    misconfiguration. Call after load_dotenv(), before serving.
    """
    errors: list[str] = []

    app_env = os.getenv("APP_ENV", "development").strip().lower() or "development"
    if app_env not in ("development", "test", "production"):
        errors.append("APP_ENV must be development, test or production")
        app_env = "development"
    production = app_env == "production"

    for name, maximum in _POSITIVE_INT_VARS.items():
        _check_positive_int(name, maximum, errors)

    raw_mb = os.getenv("MAX_IMAGE_UPLOAD_MB", "").strip()
    if raw_mb:
        try:
            if not (0 < float(raw_mb) <= 100):
                errors.append("MAX_IMAGE_UPLOAD_MB must be between 0 and 100")
        except ValueError:
            errors.append("MAX_IMAGE_UPLOAD_MB must be a number")

    _check_allowed_origins(production, errors)

    log_level = os.getenv("LOG_LEVEL", "").strip().upper()
    if log_level and log_level not in (
        "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"
    ):
        errors.append("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")

    redis_url = os.getenv("REDIS_URL", "").strip()
    if redis_url and urlparse(redis_url).scheme not in ("redis", "rediss"):
        errors.append("REDIS_URL must start with redis:// or rediss://")

    # 0 is meaningful here (leaderboard cache off), so this one is
    # validated separately from _POSITIVE_INT_VARS.
    cache_ttl = os.getenv("LEADERBOARD_CACHE_TTL_SECONDS", "").strip()
    if cache_ttl:
        try:
            if not (0 <= int(cache_ttl) <= 3600):
                errors.append(
                    "LEADERBOARD_CACHE_TTL_SECONDS must be between "
                    "0 and 3600"
                )
        except ValueError:
            errors.append(
                "LEADERBOARD_CACHE_TTL_SECONDS must be an integer"
            )

    deep = os.getenv("HEALTH_DEEP_CHECK", "").strip().lower()
    if deep and deep not in ("1", "true", "yes", "0", "false", "no"):
        errors.append("HEALTH_DEEP_CHECK must be true or false")
    trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "").strip().lower()
    if trust_proxy and trust_proxy not in (
        "1", "true", "yes", "0", "false", "no"
    ):
        errors.append("TRUST_PROXY_HEADERS must be true or false")

    sentry_dsn = os.getenv("SENTRY_DSN", "").strip()
    if sentry_dsn:
        parsed_dsn = urlparse(sentry_dsn)
        if parsed_dsn.scheme not in ("http", "https") or not parsed_dsn.netloc:
            errors.append("SENTRY_DSN must be an https DSN URL")

    if errors:
        raise EnvConfigError(
            "Invalid environment configuration: " + "; ".join(errors)
        )

    # Soft checks: warn, do not block startup.
    if not os.getenv("GEMINI_API_KEY", "").strip():
        logger.warning(
            "GEMINI_API_KEY is not set; AI endpoints will return 503 "
            "until it is configured"
        )
    if production and not redis_url:
        logger.warning(
            "REDIS_URL is not set in production; rate limits are "
            "per-instance only. Set REDIS_URL before running more "
            "than one instance"
        )
    return app_env
