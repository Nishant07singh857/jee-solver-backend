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
    "AI_TIMEOUT_SECONDS": 25,
    "MAX_REQUEST_BODY_BYTES": 100 * 1024 * 1024,
    "AI_MAX_OUTPUT_TOKENS": 8192,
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
    # Unset = code default (localhost + live frontend). In production
    # the localhost default is dropped by main.get_allowed_origins
    # consumers only via env, so validate the effective production
    # default: the live https frontend origin alone.
    if not os.getenv("ALLOWED_ORIGINS", "").strip():
        return
    raw = os.getenv("ALLOWED_ORIGINS", "")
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
        if parsed.username or parsed.password:
            errors.append(
                "ALLOWED_ORIGINS entries must not contain userinfo"
            )
            return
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
    if redis_url:
        parsed_redis = urlparse(redis_url)
        if parsed_redis.scheme not in ("redis", "rediss"):
            errors.append("REDIS_URL must start with redis:// or rediss://")
        elif not parsed_redis.hostname:
            errors.append("REDIS_URL must include a host")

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

    # 0 is meaningful (battle coins fully capped), like the cache TTL.
    battle_cap = os.getenv("BATTLE_DAILY_COIN_CAP", "").strip()
    if battle_cap:
        try:
            if not (0 <= int(battle_cap) <= 1_000_000):
                errors.append(
                    "BATTLE_DAILY_COIN_CAP must be between 0 and 1000000"
                )
        except ValueError:
            errors.append("BATTLE_DAILY_COIN_CAP must be an integer")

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
        # https only (http allowed solely for a localhost dev Sentry).
        if not parsed_dsn.netloc or not (
            parsed_dsn.scheme == "https"
            or (
                parsed_dsn.scheme == "http"
                and (parsed_dsn.hostname or "") in ("localhost", "127.0.0.1")
                and not production
            )
        ):
            errors.append("SENTRY_DSN must be an https DSN URL")

    # Sweep additions: validate the newer operator knobs too.
    for name in ("AUTH_CHECK_REVOKED",):
        value = os.getenv(name, "").strip().lower()
        if value and value not in ("1", "true", "yes", "0", "false", "no"):
            errors.append(f"{name} must be true or false")
    hops = os.getenv("TRUSTED_PROXY_HOPS", "").strip()
    if hops:
        try:
            if not (1 <= int(hops) <= 10):
                errors.append("TRUSTED_PROXY_HOPS must be between 1 and 10")
        except ValueError:
            errors.append("TRUSTED_PROXY_HOPS must be an integer")
    ready_cache = os.getenv("READY_CACHE_SECONDS", "").strip()
    if ready_cache:
        try:
            if not (0 <= int(ready_cache) <= 300):
                errors.append("READY_CACHE_SECONDS must be between 0 and 300")
        except ValueError:
            errors.append("READY_CACHE_SECONDS must be an integer")
    import re as _re

    for _model_var in ("NVIDIA_MODEL", "GROQ_MODEL", "GROQ_VISION_MODEL"):
        _model_value = os.getenv(_model_var, "").strip()
        if _model_value and not _re.fullmatch(
            r"[A-Za-z0-9._/-]{1,120}", _model_value
        ):
            errors.append(f"{_model_var} contains invalid characters")

    if errors:
        raise EnvConfigError(
            "Invalid environment configuration: " + "; ".join(errors)
        )

    # Soft checks: warn, do not block startup.
    if not (
        os.getenv("NVIDIA_API_KEY", "").strip()
        or os.getenv("GROQ_API_KEY", "").strip()
    ):
        logger.warning(
            "Neither NVIDIA_API_KEY nor GROQ_API_KEY is set; AI "
            "endpoints will return 503 until one is configured"
        )
    if production and not redis_url:
        logger.warning(
            "REDIS_URL is not set in production; rate limits are "
            "per-instance only. Set REDIS_URL before running more "
            "than one instance"
        )
    return app_env
