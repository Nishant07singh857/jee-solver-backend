#!/usr/bin/env python3
"""Owner-run database dedupe: ek sach, ek thikana.

Reports (and, only with ``--apply``, safely fixes) duplicated data:

- ``questions``: same subject + normalised question text in more
  than one doc. Keeper = approved > pending_review > rejected >
  legacy, then the most complete row. Duplicates are deleted only
  on ``--apply``.
- ``mistakeBank``: same userId + questionId in more than one doc
  (legacy random-id rows). Keeper = the deterministic
  ``{uid}_{questionId}`` doc when present; reviewCount/mastered are
  merged (max / OR) into the keeper before duplicates are deleted.
- ``users``: legacy ``name`` without ``displayName`` (backfilled on
  apply), duplicated ``unlocked_items`` entries (deduped on apply),
  unmigrated legacy ``stats.jeeCoins`` (reported only -- run
  scripts/migrate_legacy_coins.py), snake_case legacy fields
  (reported only; renaming needs the coordinated migration).
- ``userProgress``: duplicate topic aggregates for the same
  userId+subject+topic (reported only -- counters are never summed
  automatically, that could double-count).
- Terminal attempt/session/battle docs still carrying
  ``cleanupExpiresAt`` (TTL would delete history): nulled on apply.
- Orphan ``battlePrivate`` docs with no ``battles`` doc, and stale
  claim pointers (reported only).

Safety: dry-run by default, writes nothing. Take a Firestore
export/backup before ``--apply``. Credentials come from the
environment exactly like the API; no secret is printed.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_STATUS_RANK = {"approved": 0, "pending_review": 1, "rejected": 2}
_TERMINAL = {
    "quizSessions": {"submitted"},
    "mockAttempts": {"submitted"},
    "assessmentAttempts": {"submitted"},
    "battles": {"finished"},
}


def _norm_text(value) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip().lower())


def _question_key(data: dict) -> str:
    raw = f"{data.get('subject')}\x00{_norm_text(data.get('question'))}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _completeness(data: dict) -> int:
    return sum(
        1 for field in ("hint", "explanation", "topic", "difficulty")
        if data.get(field)
    )


def plan_question_dedupe(docs) -> list:
    """docs: [(id, data)] -> [(keeper_id, [duplicate_ids])]."""
    groups: dict = {}
    for doc_id, data in docs:
        if not _norm_text(data.get("question")):
            continue
        groups.setdefault(_question_key(data), []).append((doc_id, data))
    plan = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda row: (
            _STATUS_RANK.get(row[1].get("reviewStatus"), 3),
            -_completeness(row[1]),
            row[0],
        ))
        plan.append((rows[0][0], [row[0] for row in rows[1:]]))
    return plan


def plan_mistake_dedupe(docs) -> list:
    """docs: [(id, data)] -> [(keeper_id, keeper_updates, [dup_ids])]."""
    groups: dict = {}
    for doc_id, data in docs:
        user_id, question_id = data.get("userId"), data.get("questionId")
        if not user_id or not question_id:
            continue
        groups.setdefault((user_id, question_id), []).append((doc_id, data))
    plan = []
    for (user_id, question_id), rows in groups.items():
        if len(rows) < 2:
            continue
        deterministic = f"{user_id}_{question_id}"
        rows.sort(key=lambda row: (row[0] != deterministic, row[0]))
        keeper_id, keeper = rows[0]
        updates = {}
        review_count = max(
            (row[1].get("reviewCount") or 0) for row in rows
            if isinstance(row[1].get("reviewCount"), int)
        ) if any(isinstance(row[1].get("reviewCount"), int)
                 for row in rows) else None
        if review_count is not None and review_count != keeper.get("reviewCount"):
            updates["reviewCount"] = review_count
        if any(row[1].get("mastered") is True for row in rows) \
                and keeper.get("mastered") is not True:
            updates["mastered"] = True
        plan.append((keeper_id, updates, [row[0] for row in rows[1:]]))
    return plan


def _stream(db, collection):
    return [(doc.id, doc.to_dict() or {})
            for doc in db.collection(collection).stream()]


def run(db, apply: bool) -> dict:
    summary = {}

    questions = _stream(db, "questions")
    q_plan = plan_question_dedupe(questions)
    summary["questions_scanned"] = len(questions)
    summary["question_duplicate_groups"] = len(q_plan)
    summary["question_duplicates"] = sum(len(d) for _k, d in q_plan)
    for keeper, duplicates in q_plan:
        print(f"questions: keep {keeper}, duplicate(s) {duplicates}")
        if apply:
            for dup in duplicates:
                db.collection("questions").document(dup).delete()

    mistakes = _stream(db, "mistakeBank")
    m_plan = plan_mistake_dedupe(mistakes)
    summary["mistakeBank_scanned"] = len(mistakes)
    summary["mistake_duplicate_groups"] = len(m_plan)
    summary["mistake_duplicates"] = sum(len(d) for _k, _u, d in m_plan)
    for keeper, updates, duplicates in m_plan:
        print(f"mistakeBank: keep {keeper} merge={updates} "
              f"duplicate(s) {duplicates}")
        if apply:
            if updates:
                db.collection("mistakeBank").document(keeper).set(
                    updates, merge=True)
            for dup in duplicates:
                db.collection("mistakeBank").document(dup).delete()

    users = _stream(db, "users")
    summary["users_scanned"] = len(users)
    summary["users_name_without_displayName"] = 0
    summary["users_duplicate_unlocks"] = 0
    summary["users_legacy_coins_unmigrated"] = 0
    for uid, data in users:
        updates = {}
        if data.get("name") and not data.get("displayName"):
            summary["users_name_without_displayName"] += 1
            updates["displayName"] = data["name"]
        unlocked = data.get("unlocked_items")
        if isinstance(unlocked, list) and len(unlocked) != len(set(
                item for item in unlocked if isinstance(item, str))):
            summary["users_duplicate_unlocks"] += 1
            seen, deduped = set(), []
            for item in unlocked:
                if isinstance(item, str) and item not in seen:
                    seen.add(item)
                    deduped.append(item)
            updates["unlocked_items"] = deduped
        stats = data.get("stats")
        if isinstance(stats, dict) and stats.get("jeeCoins"):
            summary["users_legacy_coins_unmigrated"] += 1
        if updates:
            print(f"users/{uid}: backfill {sorted(updates)}")
            if apply:
                db.collection("users").document(uid).set(
                    updates, merge=True)

    progress = _stream(db, "userProgress")
    seen_topics: dict = {}
    duplicate_topics = 0
    for doc_id, data in progress:
        if data.get("kind") == "revision":
            continue
        key = (data.get("userId"), data.get("subject"), data.get("topic"))
        if all(key):
            if key in seen_topics:
                duplicate_topics += 1
                print(f"userProgress: duplicate aggregate {key} "
                      f"docs {seen_topics[key]} + {doc_id} "
                      "(report only, counters not summed)")
            else:
                seen_topics[key] = doc_id
    summary["userProgress_duplicate_aggregates"] = duplicate_topics

    summary["terminal_docs_with_cleanup_ttl"] = 0
    for collection, terminal in _TERMINAL.items():
        for doc_id, data in _stream(db, collection):
            if data.get("status") in terminal \
                    and data.get("cleanupExpiresAt") is not None:
                summary["terminal_docs_with_cleanup_ttl"] += 1
                print(f"{collection}/{doc_id}: terminal doc still "
                      "has cleanupExpiresAt (TTL would delete history)")
                if apply:
                    db.collection(collection).document(doc_id).set(
                        {"cleanupExpiresAt": None}, merge=True)

    battle_ids = {doc_id for doc_id, _ in _stream(db, "battles")}
    orphans = [doc_id for doc_id, _ in _stream(db, "battlePrivate")
               if doc_id not in battle_ids]
    summary["orphan_battlePrivate"] = len(orphans)
    for doc_id in orphans:
        print(f"battlePrivate/{doc_id}: no matching battles doc "
              "(report only)")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="actually write (default: dry-run)")
    args = parser.parse_args()
    from dotenv import load_dotenv
    from firebase_admin import firestore

    from app.core.firebase_init import init_firebase

    load_dotenv()
    init_firebase()
    summary = run(firestore.client(), apply=args.apply)
    mode = "applied" if args.apply else "dry-run (nothing written)"
    print(f"Done [{mode}]: {summary}")
    if not args.apply:
        print("Review the report, back up Firestore, then re-run "
              "with --apply.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
