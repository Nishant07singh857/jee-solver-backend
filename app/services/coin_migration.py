"""One-time migration of the stranded legacy ``stats.jeeCoins`` balance.

History (P1 flag): older clients kept the coin balance at
``users/{uid}.stats.jeeCoins``; the server-side economy uses the
top-level ``jeeCoins`` field. Balances left under ``stats`` were
stranded -- invisible to the store, leaderboard and every award.

``plan_legacy_coin_migration`` is a pure function over a user document
dict: given the stored doc it returns the Firestore field updates that
merge the legacy balance into the top-level balance exactly once, or
``None`` when there is nothing to do. It is shared by:

- the request handlers in ``app.api.v1.endpoints.users`` (migration
  runs opportunistically on the user's first server calls --
  ``POST /users/session/sync`` and every coin-touching transaction), and
- ``scripts/migrate_legacy_coins.py`` (owner-run backfill, dry-run by
  default; never run against real data by this code).

Idempotency is double-guarded: the ``legacyCoinsMigrated`` flag is set
in the same write that merges the balance, and ``stats.jeeCoins`` is
zeroed, so re-running (concurrently or months later) can never add the
legacy amount twice. Other ``stats`` fields are preserved untouched.
"""

from __future__ import annotations

import math

MAX_BALANCE = 10_000_000


def _bounded_int(value, default=0, minimum=0, maximum=MAX_BALANCE) -> int:
    """Coerce a stored Firestore value to a sane bounded int.

    Stored docs may contain client-written junk (the economy used to be
    client-authoritative), so never trust the stored type/range.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        # NaN/inf in a stored doc must not 500 every coin endpoint.
        return default
    return max(minimum, min(maximum, int(value)))


def plan_legacy_coin_migration(data: dict | None) -> dict | None:
    """Return field updates merging ``stats.jeeCoins`` once, else None.

    ``data`` is the current ``users/{uid}`` document (or ``None`` /
    empty when it does not exist -- then there is nothing to migrate
    and the caller must not create a doc just for this).

    The returned dict is meant for a merge-write inside the same
    transaction that read ``data``. Keys:

    - ``jeeCoins``: top-level balance + legacy amount (capped).
    - ``legacyCoinsMigrated``: True (the idempotency flag).
    - ``legacyCoinsMergedAmount``: how many coins were merged (audit).
    - ``stats``: the original stats map with ``jeeCoins`` zeroed;
      only present when a stats map exists.
    """
    if not data:
        return None
    if data.get("legacyCoinsMigrated"):
        return None
    stats = data.get("stats")
    stats = stats if isinstance(stats, dict) else None
    legacy = _bounded_int(stats.get("jeeCoins", 0)) if stats else 0
    current = _bounded_int(data.get("jeeCoins", 0))
    updates = {
        "jeeCoins": min(MAX_BALANCE, current + legacy),
        "legacyCoinsMigrated": True,
        "legacyCoinsMergedAmount": legacy,
    }
    if stats is not None:
        # Zero the stranded field so nothing can merge it a second
        # time even if the flag above is ever lost; keep every other
        # stats field exactly as stored.
        updates["stats"] = {**stats, "jeeCoins": 0}
    return updates


def merged_balance(data: dict | None, updates: dict | None) -> int:
    """Balance after applying ``updates`` (or the stored balance)."""
    if updates is not None:
        return updates["jeeCoins"]
    return _bounded_int((data or {}).get("jeeCoins", 0))
