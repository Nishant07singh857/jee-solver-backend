"""Tiny in-process TTL cache for safe, shared, non-private data (L16).

Only data that is identical for every caller may go in here -- today
that is the leaderboard's raw top-N rows (name/coins/streak/wins;
the per-caller ``isCurrentUser`` flag is rendered after the cache
lookup, never stored). Private/user-specific responses are never
cached, and authenticated API responses still carry
``Cache-Control: no-store`` (see main.SecurityMiddleware) except the
static syllabus topics list.

Per-instance by design: each backend instance has its own copy, so
staleness is bounded by the TTL (default 30s for the leaderboard,
``LEADERBOARD_CACHE_TTL_SECONDS``, 0 disables). There is no
cross-instance invalidation; coin writes become visible on the
leaderboard within one TTL. If that ever matters, move this to Redis
(the rate limiter already consumes ``REDIS_URL``) -- the get/set
shape here is deliberately Redis-shaped.

Bounded: at most ``_MAX_ENTRIES`` keys; expired entries are swept on
insert and the oldest entry is evicted past the cap, so cache keys
cannot grow process memory without bound.
"""

from __future__ import annotations

import os
import threading
import time

_MAX_ENTRIES = 256

_lock = threading.Lock()
# key -> (expires_at_monotonic, value)
_entries: dict[str, tuple[float, object]] = {}
_hits = 0
_misses = 0


def ttl_from_env(name: str, default: int) -> int:
    """Non-negative int env (0 = disabled); junk falls back to default."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def cache_get(key: str):
    """Return the cached value or None (miss/expired)."""
    global _hits, _misses
    now = time.monotonic()
    with _lock:
        entry = _entries.get(key)
        if entry is None or entry[0] <= now:
            if entry is not None:
                del _entries[key]
            _misses += 1
            return None
        _hits += 1
        return entry[1]


def cache_set(key: str, value, ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    now = time.monotonic()
    with _lock:
        if len(_entries) >= _MAX_ENTRIES and key not in _entries:
            expired = [k for k, (exp, _) in _entries.items() if exp <= now]
            for k in expired:
                del _entries[k]
            while len(_entries) >= _MAX_ENTRIES:
                oldest = min(_entries, key=lambda k: _entries[k][0])
                del _entries[oldest]
        _entries[key] = (now + ttl_seconds, value)


def cache_invalidate(prefix: str = "") -> None:
    """Drop keys starting with ``prefix`` (all keys when empty)."""
    with _lock:
        for key in [k for k in _entries if k.startswith(prefix)]:
            del _entries[key]


def cache_stats() -> dict:
    """Aggregate-only counters for /api/v1/metrics (no keys/values)."""
    with _lock:
        return {
            "entries": len(_entries),
            "hits": _hits,
            "misses": _misses,
        }


def reset_cache() -> None:
    """Clear entries and counters (tests)."""
    global _hits, _misses
    with _lock:
        _entries.clear()
        _hits = 0
        _misses = 0
