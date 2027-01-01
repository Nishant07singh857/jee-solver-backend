"""Per-user rate limiting for LLM-backed endpoints (P2, item 16).

Two backends, chosen by environment:

- ``REDIS_URL`` set -> shared Redis store, so every backend instance
  enforces the same per-user budget (fixed-window counter,
  ``INCRBY`` + ``EXPIRE``; atomic in Redis). This is the mode a
  multi-instance deployment must use. Running/provisioning Redis is
  the owner's deploy step; this code only consumes the URL.
- ``REDIS_URL`` unset (local dev, tests, single instance) -> the
  in-memory sliding-window limiter. Nothing breaks without Redis:
  the ``redis`` package is imported lazily, only when a URL is set.

If Redis is configured but unreachable (or the package is missing),
the limiter logs an error and falls back to the in-memory bucket for
that request rather than failing every AI call or -- worse -- letting
requests through unlimited. Per-instance limiting is weaker than the
shared budget, so the log line is the signal to fix Redis.

Weighted limits: heavy routes (quiz generation, vision, multi-call
RAG -- see ``enforce_heavy_llm_rate_limit`` call sites) cost
``LLM_RATE_LIMIT_HEAVY_WEIGHT`` units (default 4) of the same budget
instead of 1, so a user cannot spend the whole window on the most
expensive endpoints. Budget: ``LLM_RATE_LIMIT_MAX_REQUESTS`` units
(default 20) per ``LLM_RATE_LIMIT_WINDOW_SECONDS`` (default 600) per
user. With the defaults a user gets e.g. 20 chat replies, or 5 heavy
generations, or a mix, per 10 minutes.

Runtime fix (F-2): a charge is refunded when the request ends in a
4xx (validation/upload/topic errors) -- the dependency runs before
body validation, so without the refund five bad photo uploads locked
a student out of every AI feature for the whole window. The refund
is wired in main.SecurityMiddleware via the per-request charge list
below; 5xx keeps the charge (the model may already have been billed)
and 429 obviously keeps it. Explanation calls (one per quiz question,
prefetched by the client) have their own generous bucket
(``llm_light``, default 90/600s) so two quizzes in one sitting do
not exhaust the shared LLM budget.

P3 re-audit: LLM routes were the only limited surface. Non-LLM writes
(mock/assessment start+submit, store purchase, record-progress,
streak, session sync) and expensive reads (leaderboard, analytics)
now have their own generous buckets (``enforce_write_rate_limit`` /
``enforce_read_rate_limit``) so a scripted client cannot spam
Firestore writes/reads unbounded. Buckets are independent: exhausting
the write bucket does not block chat, and vice versa.
"""

from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from collections import defaultdict, deque

from fastapi import Depends, HTTPException

from app.core.auth import get_current_user

logger = logging.getLogger(__name__)

_prod_no_redis_warned = False

_DEFAULT_MAX_REQUESTS = 20
_DEFAULT_WINDOW_SECONDS = 600
_DEFAULT_HEAVY_WEIGHT = 4

_lock = threading.Lock()
# (bucket, uid) -> deque[(timestamp, weight)]
_hits: dict[tuple[str, str], deque] = defaultdict(deque)
# Sweep expired buckets once the map grows past this many keys, so a
# stream of distinct uids cannot grow process memory without bound.
_SWEEP_THRESHOLD = 10_000

_redis_client = None
_redis_url_seen: str | None = None


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _limits() -> tuple[int, int]:
    return (
        _positive_int_env("LLM_RATE_LIMIT_MAX_REQUESTS", _DEFAULT_MAX_REQUESTS),
        _positive_int_env(
            "LLM_RATE_LIMIT_WINDOW_SECONDS", _DEFAULT_WINDOW_SECONDS
        ),
    )


def heavy_weight() -> int:
    return _positive_int_env(
        "LLM_RATE_LIMIT_HEAVY_WEIGHT", _DEFAULT_HEAVY_WEIGHT
    )


_BUCKET_MESSAGES = {
    "llm": "more AI requests",
    "llm_light": "more AI explanations",
    "read": "more requests",
    "write": "more requests",
}


def _rate_limited(retry_after: int, bucket: str = "llm") -> HTTPException:
    # Message names the bucket that actually filled (runtime L-7:
    # read/write 429s used to say "more AI requests").
    what = _BUCKET_MESSAGES.get(bucket, "more requests")
    return HTTPException(
        status_code=429,
        detail=f"Rate limit exceeded. Please wait a bit before making {what}.",
        headers={"Retry-After": str(max(1, retry_after))},
    )


# ----------------------------------------------------------------------
# Per-request charge tracking + 4xx refund (F-2)
# ----------------------------------------------------------------------
# The rate-limit dependency charges before FastAPI validates the body
# (and before upload validation inside handlers), so an invalid
# request used to spend LLM budget. Every successful charge during a
# request is recorded in this context-local list; the outermost
# middleware calls refund_llm_charges() when the final status is a
# 4xx (other than 429), returning the units. Sync handlers run in a
# threadpool with a copied context, but the list object is shared by
# reference, so appends there are visible to the middleware.
_request_charges: contextvars.ContextVar = contextvars.ContextVar(
    "rate_limit_charges", default=None
)

# Buckets whose charges are refunded on 4xx. Read/write buckets are
# anti-spam ceilings: a scripted client probing with invalid writes
# must still hit them, so only the (paid) LLM budgets refund.
_REFUNDABLE_BUCKETS = frozenset({"llm", "llm_light"})


def begin_charge_tracking() -> contextvars.Token:
    return _request_charges.set([])


def end_charge_tracking(token: contextvars.Token) -> None:
    _request_charges.reset(token)


def _record_charge(bucket: str, uid: str, weight: int,
                   stamp: float | None, redis_key: str | None) -> None:
    charges = _request_charges.get()
    if charges is not None and bucket in _REFUNDABLE_BUCKETS:
        charges.append({
            "bucket": bucket, "uid": uid, "weight": weight,
            "stamp": stamp, "redis_key": redis_key,
        })


def refund_llm_charges() -> int:
    """Return this request's LLM charges (4xx path). Returns count."""
    charges = _request_charges.get() or []
    refunded = 0
    for charge in charges:
        try:
            if charge["redis_key"]:
                client = _get_redis_client(os.getenv("REDIS_URL", "").strip())
                client.incrby(charge["redis_key"], -charge["weight"])
            else:
                with _lock:
                    bucket = _hits.get((charge["bucket"], charge["uid"]))
                    if bucket:
                        # Remove the exact entry this request added
                        # (timestamp+weight), not just any unit.
                        for entry in list(bucket):
                            if entry == (charge["stamp"], charge["weight"]):
                                bucket.remove(entry)
                                break
            refunded += 1
        except Exception:
            logger.warning("Rate-limit refund failed for bucket %s",
                           charge["bucket"])
    charges.clear()
    return refunded


# ----------------------------------------------------------------------
# In-memory sliding window (fallback / single instance)
# ----------------------------------------------------------------------

def _check_memory(bucket_name: str, uid: str, weight: int,
                  max_requests: int, window_seconds: int) -> float:
    now = time.monotonic()
    cutoff = now - window_seconds
    with _lock:
        if len(_hits) > _SWEEP_THRESHOLD:
            # Evict keys whose newest hit is outside any plausible
            # window (windows are capped at a day by env validation).
            stale = [
                key for key, hits in _hits.items()
                if not hits or hits[-1][0] <= now - 86_400
            ]
            for key in stale:
                del _hits[key]
        bucket = _hits[(bucket_name, uid)]
        while bucket and bucket[0][0] <= cutoff:
            bucket.popleft()
        used = sum(w for _, w in bucket)
        if bucket and used + weight > max_requests:
            retry_after = int(bucket[0][0] + window_seconds - now) + 1
            raise _rate_limited(retry_after, bucket_name)
        bucket.append((now, weight))
        return now


# ----------------------------------------------------------------------
# Redis fixed window (shared store for multi-instance deploys)
# ----------------------------------------------------------------------

def _get_redis_client(url: str):
    """Cached redis-py client; imported lazily so no-Redis runs and
    tests never need the package installed."""
    global _redis_client, _redis_url_seen
    if _redis_client is not None and _redis_url_seen == url:
        return _redis_client
    import redis  # local import: optional at runtime without REDIS_URL

    _redis_client = redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
    _redis_url_seen = url
    return _redis_client


def _check_redis(client, bucket_name: str, uid: str, weight: int,
                 max_requests: int, window_seconds: int) -> str:
    """Fixed-window counter: one key per user per window.

    INCRBY is atomic across instances. A request that would exceed
    the budget is rolled back (INCRBY -weight) so blocked retries do
    not inflate the counter; the window still resets on schedule.
    """
    window_start = int(time.time()) // window_seconds
    key = f"jee:ratelimit:{bucket_name}:{uid}:{window_start}"
    pipe = client.pipeline()
    pipe.incrby(key, weight)
    pipe.expire(key, window_seconds + 1)
    pipe.ttl(key)
    used, _expire_ok, ttl = pipe.execute()
    # First request in a window is always allowed (see check_rate_limit).
    if int(used) > max_requests and int(used) - weight > 0:
        try:
            client.incrby(key, -weight)
        except Exception:
            logger.warning("Rate-limit rollback failed")
        retry_after = int(ttl) if ttl and int(ttl) > 0 else window_seconds
        raise _rate_limited(retry_after, bucket_name)
    return key


def check_rate_limit(uid: str, weight: int = 1, bucket: str = "llm",
                     max_requests: int | None = None,
                     window_seconds: int | None = None) -> None:
    """Record one request for ``uid`` or raise HTTP 429 when over limit.

    ``weight`` is how many budget units this request costs (heavy LLM
    routes cost more). A single request heavier than the whole budget
    is still allowed once per window in the memory backend only when
    the bucket is empty -- otherwise a misconfigured tiny budget
    would lock a route out entirely; the Redis backend counts it the
    same way (first request may exceed, the rest are blocked until
    the window resets). In practice keep budget >= heavy weight.
    """
    weight = max(1, int(weight))
    default_max, default_window = _limits()
    if max_requests is None:
        max_requests = default_max
    if window_seconds is None:
        window_seconds = default_window
    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url and os.getenv("APP_ENV", "").strip().lower() == "production":
        # Ek baar saaf chetaavni: bina Redis limit per-instance hai,
        # restart par reset hoti hai. Single instance par chalega,
        # scale se pehle REDIS_URL zaroori hai.
        global _prod_no_redis_warned
        if not _prod_no_redis_warned:
            _prod_no_redis_warned = True
            logger.warning(
                "APP_ENV=production but REDIS_URL is not set: rate "
                "limits are per-instance in-memory and reset on "
                "restart. Set REDIS_URL before scaling out."
            )
    if redis_url:
        try:
            client = _get_redis_client(redis_url)
            key = _check_redis(
                client, bucket, uid, weight, max_requests, window_seconds
            )
            _record_charge(bucket, uid, weight, None, key)
            return
        except HTTPException:
            raise
        except Exception:
            # Redis configured but broken: never fail open unlimited
            # and never 500 every AI call -- fall back to the
            # per-instance bucket and make noise in the logs.
            logger.exception(
                "Redis rate-limit store unavailable; falling back to "
                "per-instance in-memory limiting. Fix REDIS_URL/Redis "
                "before running multiple instances."
            )
    stamp = _check_memory(bucket, uid, weight, max_requests, window_seconds)
    _record_charge(bucket, uid, weight, stamp, None)


def enforce_llm_rate_limit(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """FastAPI dependency: authenticated user + standard LLM limit."""
    check_rate_limit(current_user["uid"], weight=1)
    return current_user


def enforce_light_llm_rate_limit(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """FastAPI dependency for per-question explanation calls.

    Separate, generous budget (default 90 units / 600s, env
    EXPLANATION_RATE_LIMIT_*): a 30-question quiz prefetches up to 30
    explanations, so sharing the 20-unit LLM budget locked students
    out mid-second-quiz (runtime flow 3). Still a hard ceiling
    against scripted explanation farming, and 4xx-refunded like the
    main LLM bucket.
    """
    max_requests, window = _bucket_limits("EXPLANATION_RATE_LIMIT", 90, 600)
    check_rate_limit(current_user["uid"], bucket="llm_light",
                     max_requests=max_requests, window_seconds=window)
    return current_user


def enforce_heavy_llm_rate_limit(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """FastAPI dependency for expensive LLM routes (weighted limit).

    Used by quiz generation, vision endpoints and multi-call RAG
    routes, which cost several model calls / large outputs per
    request compared to a single chat reply.
    """
    check_rate_limit(current_user["uid"], weight=heavy_weight())
    return current_user


def _bucket_limits(prefix: str, default_max: int,
                   default_window: int) -> tuple[int, int]:
    return (
        _positive_int_env(f"{prefix}_MAX_REQUESTS", default_max),
        _positive_int_env(f"{prefix}_WINDOW_SECONDS", default_window),
    )


def enforce_write_rate_limit(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Authenticated user + non-LLM write budget (default 120/min).

    Generous for a human tapping through the app, a hard ceiling for
    a script farming Firestore writes (attempt docs, progress rows).
    """
    max_requests, window = _bucket_limits("WRITE_RATE_LIMIT", 120, 60)
    check_rate_limit(current_user["uid"], bucket="write",
                     max_requests=max_requests, window_seconds=window)
    return current_user


def enforce_read_rate_limit(
    current_user: dict = Depends(get_current_user),
) -> dict:
    """Authenticated user + expensive-read budget (default 300/min)."""
    max_requests, window = _bucket_limits("READ_RATE_LIMIT", 300, 60)
    check_rate_limit(current_user["uid"], bucket="read",
                     max_requests=max_requests, window_seconds=window)
    return current_user


def reset_rate_limits() -> None:
    """Clear in-memory buckets and the cached Redis client (tests)."""
    global _redis_client, _redis_url_seen
    with _lock:
        _hits.clear()
    from app.core.ip_throttle import reset_auth_failures

    reset_auth_failures()
    _redis_client = None
    _redis_url_seen = None
