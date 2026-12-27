#!/usr/bin/env python3
"""Owner-run backfill: merge stranded ``stats.jeeCoins`` balances.

The API already migrates each user opportunistically on their first
server call (POST /users/session/sync and every coin-touching
endpoint), so this script is only needed to fix up users who may not
return soon -- e.g. so the leaderboard is right for everyone at once.

Safety:
- Dry-run by default: prints what WOULD change, writes nothing.
  Pass ``--apply`` to actually write.
- Idempotent: the same ``plan_legacy_coin_migration`` the API uses;
  users already migrated (flag set / stats zeroed) are skipped, so
  re-running after a partial run is safe.
- Credentials come from the environment exactly like the API
  (``FIREBASE_SERVICE_ACCOUNT_JSON`` or
  ``GOOGLE_APPLICATION_CREDENTIALS`` pointing outside the repo).
  Never commit a key file; never paste a key into this script.

Usage (from the backend repo root, with the venv active):
    python scripts/migrate_legacy_coins.py            # dry-run
    python scripts/migrate_legacy_coins.py --apply    # write
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.coin_migration import plan_legacy_coin_migration  # noqa: E402


def process_users(db, apply: bool) -> dict:
    """Scan users, optionally apply the merge. Returns summary counts.

    Split from main() so tests can drive it with a fake Firestore.
    """
    summary = {"scanned": 0, "would_migrate": 0, "coins_merged": 0}
    for doc in db.collection("users").stream():
        summary["scanned"] += 1
        updates = plan_legacy_coin_migration(doc.to_dict() or {})
        if not updates:
            continue
        amount = updates["legacyCoinsMergedAmount"]
        summary["would_migrate"] += 1
        summary["coins_merged"] += amount
        action = "MIGRATE" if apply else "WOULD MIGRATE"
        print(f"{action} users/{doc.id}: +{amount} legacy coins "
              f"-> jeeCoins={updates['jeeCoins']}")
        if apply:
            # Transactional re-read + plan: a concurrent coin award
            # or API-side migration between scan and write must not
            # be overwritten or double-merged.
            from firebase_admin import firestore

            from app.core.firestore_txn import txn_get

            ref = db.collection("users").document(doc.id)

            @firestore.transactional
            def work(transaction):
                fresh = txn_get(transaction, ref)
                fresh_updates = plan_legacy_coin_migration(
                    (fresh.to_dict() or {}) if fresh.exists else {}
                )
                if fresh_updates:
                    transaction.set(ref, fresh_updates, merge=True)
                return fresh_updates

            work(db.transaction())
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="actually write (default is a dry-run that writes nothing)",
    )
    args = parser.parse_args()

    # Imported here so --help / tests never need Firebase configured.
    from dotenv import load_dotenv
    from firebase_admin import firestore

    from app.core.firebase_init import init_firebase

    load_dotenv()
    init_firebase()  # fail-closed on missing/invalid env credentials
    db = firestore.client()

    summary = process_users(db, apply=args.apply)
    mode = "applied" if args.apply else "dry-run (nothing written)"
    print(
        f"Done [{mode}]: scanned={summary['scanned']} "
        f"migrated={summary['would_migrate']} "
        f"coins_merged={summary['coins_merged']}"
    )
    if not args.apply and summary["would_migrate"]:
        print("Re-run with --apply to write these changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
