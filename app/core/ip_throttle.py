"""Per-IP throttle for failed authentication (runtime F-9 / M-2).

Authenticated routes are per-uid rate limited, but a flood of
fake/expired tokens used to be processed with no limit at all
(300-1000 bad-token requests, zero 429s in the runtime audit) --
each one costs a Firebase token verification.

Design (app-level, defence in depth; a proxy/CDN limit is still the
right outer layer):

- Only *failures* count. A valid token is never throttled, even from
  an IP that is over the failure budget (shared NAT / college wifi:
  one attacker's flood must not lock out real students).
- Per IP: more than ``UNAUTH_RATE_LIMIT_MAX_FAILURES`` (default 60)
  auth failures per ``UNAUTH_RATE_LIMIT_WINDOW_SECONDS`` (default
  60) and further failures are answered 429 + Retry-After instead
  of 401.
- The same bad token replayed ``UNAUTH_TOKEN_REPLAY_LIMIT``
  (default 5) times in the window is rejected with 429 *before*
  verification, so replay floods stop costing verification CPU.
  Tokens are stored only as SHA-256 hashes, bounded and expiring.
- IP is the direct peer (``request.client.host``). X-Forwarded-For
  is honoured only when ``TRUST_PROXY_HEADERS=true`` (operator sets
  it only behind a proxy that strips/sets the header itself --
  otherwise it is client-spoofable and would defeat the limit).

In-memory per instance, like the fallback rate limiter; with
multiple instances each enforces its own budget (weaker, still a
ceiling). State is bounded: stale IPs/tokens are swept.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import threading
import time
from collections import defaultdict, deque

logger = logging.getLogger(__name__)

_lock = threading.Lock()
# ip -> deque[failure timestamps]
_ip_failures: dict[str, deque] = defaultdict(deque)
# token hash -> deque[failure timestamps]
_token_failures: dict[str, deque] = defaultdict(deque)
_SWEEP_THRESHOLD = 10_000


def _positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _limits() -> tuple[int, int, int]:
    return (
        _positive_int_env("UNAUTH_RATE_LIMIT_MAX_FAILURES", 60),
        _positive_int_env("UNAUTH_RATE_LIMIT_WINDOW_SECONDS", 60),
        _positive_int_env("UNAUTH_TOKEN_REPLAY_LIMIT", 5),
    )


def client_ip(request) -> str:
    """Direct peer IP, or the trusted-proxy X-Forwarded-For hop.

    Sweep M2: the FIRST XFF entry is client-controlled even behind a
    proxy (a client can prepend a fake IP). With
    ``TRUSTED_PROXY_HOPS`` trusted proxies (default 1), the real
    client is the entry that many hops from the right -- the one
    the outermost trusted proxy appended. The value must parse as
    an IP or it is ignored.
    """
    if os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in (
        "1", "true", "yes",
    ):
        forwarded = request.headers.get("x-forwarded-for", "")
        parts = [part.strip() for part in forwarded.split(",") if part.strip()]
        try:
            hops = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))
        except ValueError:
            hops = 1
        hops = max(1, min(hops, 10))
        if len(parts) >= hops:
            candidate = parts[-hops]
            try:
                return str(ipaddress.ip_address(candidate))[:64]
            except ValueError:
                pass
    client = getattr(request, "client", None)
    return (client.host if client and client.host else "unknown")[:64]


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "ignore")).hexdigest()


def _prune(bucket: deque, cutoff: float) -> None:
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()


def _sweep(now: float, window: int) -> None:
    if len(_ip_failures) + len(_token_failures) <= _SWEEP_THRESHOLD:
        return
    cutoff = now - window
    for store in (_ip_failures, _token_failures):
        stale = [
            key for key, hits in store.items()
            if not hits or hits[-1] <= cutoff
        ]
        for key in stale:
            del store[key]


def replay_throttled(token: str) -> int | None:
    """Retry-After seconds if this exact bad token is replay-flooding.

    Checked before verification: a token that already failed
    ``UNAUTH_TOKEN_REPLAY_LIMIT`` times in the window cannot become
    valid, so verifying it again only burns CPU.
    """
    if not token:
        return None
    _max_failures, window, replay_limit = _limits()
    now = time.monotonic()
    with _lock:
        bucket = _token_failures.get(token_hash(token))
        if not bucket:
            return None
        _prune(bucket, now - window)
        if len(bucket) >= replay_limit:
            return max(1, int(bucket[0] + window - now) + 1)
    return None


def record_auth_failure(ip: str, token: str) -> int | None:
    """Record one failed auth; return Retry-After if IP is over budget.

    The caller answers 429 instead of 401 when this returns a value.
    The failure that crosses the budget is itself answered 429.
    """
    max_failures, window, _replay = _limits()
    now = time.monotonic()
    with _lock:
        _sweep(now, window)
        ip_bucket = _ip_failures[ip]
        _prune(ip_bucket, now - window)
        # Cap growth (M2): once over budget, extra failures do not
        # keep appending -- a 60s flood must not grow memory without
        # bound. The bucket already proves the IP is throttled.
        if len(ip_bucket) <= max_failures:
            ip_bucket.append(now)
        if token:
            token_bucket = _token_failures[token_hash(token)]
            _prune(token_bucket, now - window)
            if len(token_bucket) <= _replay:
                token_bucket.append(now)
        if len(ip_bucket) > max_failures:
            return max(1, int(ip_bucket[0] + window - now) + 1)
    return None


def reset_auth_failures() -> None:
    """Clear failure state (tests)."""
    with _lock:
        _ip_failures.clear()
        _token_failures.clear()
