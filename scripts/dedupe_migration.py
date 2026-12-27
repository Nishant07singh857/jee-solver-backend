#!/usr/bin/env python3
"""Owner-run dedupe migration: ek sach, ek thikana.

Purane dohre field/record saaf karta hai, live data surakshit:
- Dry-run default: sirf batata hai kya badlega, kuch likhta nahi.
  ``--apply`` se hi write hota hai.
- Idempotent: dobara chalane par saaf doc chhod diye jaate hain.
- Koi doc delete nahi hota bina merge ke: dohra sawal/mistake
  pehle ek rakhe jaane wale record mein merge hota hai, phir
  dohra hat-ta hai. Approved sawal kabhi downgrade nahi hota.
- Credentials environment se, API ki tarah
  (``FIREBASE_SERVICE_ACCOUNT_JSON`` ya
  ``GOOGLE_APPLICATION_CREDENTIALS`` repo ke bahar). Key kabhi
  is script mein mat daalo, kabhi commit mat karo.

Canonical schema: docs/DATABASE.md.

Usage (backend repo root se):
    python scripts/dedupe_migration.py            # dry-run
    python scripts/dedupe_migration.py --apply    # write
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Collections jahan purana ``expiresAt`` twin ho sakta hai.
# Ek sach: TTL ke liye ``cleanupExpiresAt``, logic ke liye
# ``expiresAtEpoch``. ``expiresAt`` kahin TTL par mat lagao.
_TWIN_COLLECTIONS = (
    "quizSessions", "mockAttempts", "assessmentAttempts",
    "battles", "battlePrivate", "notifications", "progressRecords",
)

_STATUS_RANK = {"approved": 3, "pending_review": 2, "rejected": 1}


def _norm_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def question_content_key(data: dict) -> str:
    """Sawal ki pehchan: subject + normalized question text.

    Ek formula: mock_bank.content_hash -- wahi jo pool import
    id/contentHash aur quiz dedupe use karte hain. Pehle migration
    ka apna alag hash tha, isliye ek sawal ke do hash bann sakte
    the; ab stored contentHash bhi canonical par converge hota hai.
    """
    from app.services.mock_bank import content_hash

    return content_hash(
        str(data.get("subject") or ""),
        str(data.get("question") or ""),
    )


def plan_user_cleanup(data: dict) -> dict:
    """users/{uid}: ``name`` -> ``displayName`` (ek naam field).

    Returns update dict with ``_delete`` list, ya {} agar saaf hai.
    """
    updates: dict = {}
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        if not str(data.get("displayName") or "").strip():
            updates["displayName"] = name.strip()[:100]
        updates["_delete"] = ["name"]
    elif "name" in data:
        updates["_delete"] = ["name"]
    # Assessment twin: history ka sach assessmentAttempts hai;
    # users par copy sirf legacy fallback thi, ab hat-ti hai
    # (API attempts se padhta hai, fallback sirf padhne ke liye).
    # Sirf tab hatao jab copy khaali ho -- bhari copy owner pehle
    # attempts mein backfill verify kare, script andha delete
    # nahi karta.
    for field in ("assessmentHistory", "lastAssessment"):
        if field in data and not data.get(field):
            updates.setdefault("_delete", []).append(field)
    return updates


def plan_question_cleanup(data: dict) -> dict:
    """questions/{id}: ek sach wale field.

    - ``answer_index`` ek jawab: ``correctAnswer`` text twin hatao;
      agar sirf wahi hai toh options mein match karke answer_index
      banao.
    - ``reviewStatus`` har row par: legacy row (bina status) jo aaj
      legacy scan se serve hoti hai use ``approved`` stamp karo
      (serve hona waisa hi rahega, bas approved query se), AI row
      ya bina-jawab wali row ``pending_review`` quarantine mein --
      taaki owner migration ke baad QUESTION_POOL_LEGACY_SCAN=off
      karke dohra padhna band kar sake. Pehle se status wali row
      kabhi downgrade nahi hoti.
    - Document id hi id hai: duplicate ``id`` field hatao.
    - ``contentHash`` canonical formula par (galat-format purana
      hash bhi theek hota hai).
    """
    updates: dict = {}
    deletes: list[str] = []
    options = data.get("options") or []
    idx = data.get("answer_index")
    correct = data.get("correctAnswer")
    key_ok = isinstance(idx, int) and not isinstance(idx, bool) \
        and 0 <= idx < len(options)
    if not key_ok and isinstance(correct, str) and correct in options:
        updates["answer_index"] = options.index(correct)
        key_ok = True
    if "correctAnswer" in data and key_ok:
        deletes.append("correctAnswer")
    if "id" in data:
        deletes.append("id")
    if not data.get("reviewStatus"):
        if data.get("source") == "ai_generated" or not key_ok:
            updates["reviewStatus"] = "pending_review"
        else:
            updates["reviewStatus"] = "approved"
    if data.get("question"):
        canonical = question_content_key(data)
        if data.get("contentHash") != canonical:
            updates["contentHash"] = canonical
    if deletes:
        updates["_delete"] = deletes
    return updates


def plan_twin_cleanup(data: dict) -> dict:
    """Legacy ``expiresAt`` twin hatao jahan cleanup sach maujud
    hai ya record terminal hai (cleanupExpiresAt null)."""
    if "expiresAt" not in data:
        return {}
    if "cleanupExpiresAt" in data:
        return {"_delete": ["expiresAt"]}
    return {}


def plan_bookmark_cleanup(data: dict) -> dict:
    """userBookmarks/{uid}: har key canonical details object
    ({questionId, question, options, ..., bookmarkedAtEpoch}) ya
    gayab. Legacy true/false/'bookmarkedAt' shapes ek karo;
    maujuda details kabhi strip mat karo (revision wahi padhta
    hai) -- sirf epoch theek karo."""
    updates: dict = {}
    deletes: list[str] = []
    for key, value in (data or {}).items():
        if value is True:
            updates[key] = {"bookmarkedAtEpoch": 0}
        elif value is False or value is None:
            deletes.append(key)
        elif isinstance(value, dict):
            epoch = value.get("bookmarkedAtEpoch")
            if isinstance(epoch, bool) or not isinstance(epoch, int):
                legacy = value.get("bookmarkedAt")
                fixed = {
                    k: v for k, v in value.items()
                    if k != "bookmarkedAt"
                }
                fixed["bookmarkedAtEpoch"] = (
                    legacy if isinstance(legacy, int)
                    and not isinstance(legacy, bool) else 0
                )
                updates[key] = fixed
    if deletes:
        updates["_delete"] = deletes
    return updates


def plan_progress_cleanup(data: dict) -> dict:
    """userProgress: legacy doc par ``kind`` stamp karo shape se."""
    if data.get("kind"):
        return {}
    if "questionId" in data or "revisedCount" in data:
        return {"kind": "revision"}
    if "totalAttempts" in data or "subject" in data:
        return {"kind": "aggregate"}
    return {}


def pick_question_keeper(rows: list[tuple[str, dict]]) -> str:
    """Dohre sawalon mein keeper: approved > pending > rejected,
    phir sabse purana generatedAtEpoch, phir id."""
    def rank(item):
        doc_id, data = item
        return (
            -_STATUS_RANK.get(data.get("reviewStatus"), 0),
            data.get("generatedAtEpoch") or 0,
            doc_id,
        )
    return sorted(rows, key=rank)[0][0]


def _apply_update(ref, updates: dict) -> None:
    from firebase_admin import firestore

    payload = {k: v for k, v in updates.items() if k != "_delete"}
    for field in updates.get("_delete", []):
        payload[field] = firestore.DELETE_FIELD
    if payload:
        ref.set(payload, merge=True)


def _scan_simple(db, collection, planner, apply, summary):
    for doc in db.collection(collection).stream():
        summary["scanned"] += 1
        updates = planner(doc.to_dict() or {})
        if not updates:
            continue
        summary["would_update"] += 1
        print(f"{'UPDATE' if apply else 'WOULD UPDATE'} "
              f"{collection}/{doc.id}: {sorted(updates)}")
        if apply:
            _apply_update(
                db.collection(collection).document(doc.id), updates
            )


def _dedupe_questions(db, apply, summary):
    groups: dict[str, list[tuple[str, dict]]] = {}
    for doc in db.collection("questions").stream():
        summary["scanned"] += 1
        data = doc.to_dict() or {}
        updates = plan_question_cleanup(data)
        if updates:
            summary["would_update"] += 1
            print(f"{'UPDATE' if apply else 'WOULD UPDATE'} "
                  f"questions/{doc.id}: {sorted(updates)}")
            if apply:
                _apply_update(
                    db.collection("questions").document(doc.id), updates
                )
        if _norm_text(data.get("question")):
            groups.setdefault(
                question_content_key(data), []
            ).append((doc.id, data))
    for rows in groups.values():
        if len(rows) < 2:
            continue
        keeper = pick_question_keeper(rows)
        for doc_id, _data in rows:
            if doc_id == keeper:
                continue
            summary["would_delete"] += 1
            print(f"{'DELETE' if apply else 'WOULD DELETE'} "
                  f"questions/{doc_id} (dohra, keeper {keeper})")
            if apply:
                db.collection("questions").document(doc_id).delete()


def _dedupe_mistakes(db, apply, summary):
    groups: dict[str, list[tuple[str, dict]]] = {}
    for doc in db.collection("mistakeBank").stream():
        summary["scanned"] += 1
        data = doc.to_dict() or {}
        key = "|".join([
            str(data.get("userId", "")),
            str(data.get("questionId") or _norm_text(
                data.get("question"))),
        ])
        if data.get("userId") and key.split("|", 1)[1]:
            groups.setdefault(key, []).append((doc.id, data))
    for rows in groups.values():
        if len(rows) < 2:
            continue
        # Keeper: zyada review progress wala; merge: mastered OR,
        # reviewCount max, nextReviewDate sabse jaldi.
        rows_sorted = sorted(
            rows,
            key=lambda r: (-(r[1].get("reviewCount") or 0), r[0]),
        )
        keeper_id, keeper = rows_sorted[0]
        merged = {
            "mastered": any(r[1].get("mastered") for r in rows),
            "reviewCount": max(
                r[1].get("reviewCount") or 0 for r in rows
            ),
        }
        dates = [r[1].get("nextReviewDate") for r in rows
                 if r[1].get("nextReviewDate")]
        if dates:
            merged["nextReviewDate"] = min(dates)
        changed = any(keeper.get(k) != v for k, v in merged.items())
        if changed:
            summary["would_update"] += 1
            print(f"{'MERGE' if apply else 'WOULD MERGE'} "
                  f"mistakeBank/{keeper_id}: {sorted(merged)}")
            if apply:
                _apply_update(
                    db.collection("mistakeBank").document(keeper_id),
                    merged,
                )
        for doc_id, _data in rows_sorted[1:]:
            summary["would_delete"] += 1
            print(f"{'DELETE' if apply else 'WOULD DELETE'} "
                  f"mistakeBank/{doc_id} (dohra, keeper {keeper_id})")
            if apply:
                db.collection("mistakeBank").document(doc_id).delete()


def run(db, apply: bool) -> dict:
    summary = {"scanned": 0, "would_update": 0, "would_delete": 0}
    _scan_simple(db, "users", plan_user_cleanup, apply, summary)
    _dedupe_questions(db, apply, summary)
    _dedupe_mistakes(db, apply, summary)
    _scan_simple(
        db, "userBookmarks", plan_bookmark_cleanup, apply, summary
    )
    _scan_simple(
        db, "userProgress", plan_progress_cleanup, apply, summary
    )
    for collection in _TWIN_COLLECTIONS:
        _scan_simple(db, collection, plan_twin_cleanup, apply, summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true",
        help="actually write (default: dry-run, writes nothing)",
    )
    args = parser.parse_args()

    from dotenv import load_dotenv
    from firebase_admin import firestore

    from app.core.firebase_init import init_firebase

    load_dotenv()
    init_firebase()  # fail-closed on missing/invalid env credentials

    summary = run(firestore.client(), apply=args.apply)
    mode = "APPLIED" if args.apply else "DRY-RUN (kuch nahi likha)"
    print(f"{mode}: scanned={summary['scanned']} "
          f"updates={summary['would_update']} "
          f"deletes={summary['would_delete']}")
    if not args.apply:
        print("Asli write ke liye pehle backup (docs/BACKUP.md), "
              "phir --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
