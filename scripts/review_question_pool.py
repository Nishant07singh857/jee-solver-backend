#!/usr/bin/env python3
"""Purane AI pool (Firestore ``questions``, ~1906 rows) ki jaanch pipeline.

User ka niyam: har sawal ka right answer + explanation do baar check,
topic-wise, top JEE Mains level; bina jaanch student ko kuch nahi.
Halka/bazaaru sawal ya toh upgrade ho ya bahar rahe.

Teen mode (dry-run default, likhna sirf ``--apply`` se):

1. ``report``  -- kul ginati subject/topic/reviewStatus/source-wise,
   structural khaami (bina explanation, galat topic, duplicate) gin kar.
2. ``export-batch --size 100 --out batch.jsonl`` -- jaanch ke liye
   santulit batch (subject/topic ghuma kar) JSONL mein. Har row mein
   jawab + explanation hai taaki reviewer solve karke verify kare.
3. ``apply-decisions --in decisions.jsonl [--apply]`` -- reviewer ke
   faisle lagao. Har decision:
   {"id", "decision": "approved"|"rejected",
    "level": "top"|"medium"|"light"|"wrong",
    "reason"?, "corrected": {"answer_index"?, "explanation"?,
    "topic"?, "question"?, "options"?}}
   Niyam code mein bandhe hain:
   - approve sirf level top/medium par; light approve tabhi jab
     ``corrected.question`` se upgrade kiya gaya ho; wrong kabhi
     approve nahi (sahi karke medium/top banana padega).
   - approve se pehle wahi ``_approval_problem`` gate jo admin
     panel chalata hai (syllabus topic, 4 alag option, jawab key,
     explanation lazmi).
   - duplicate (pool ya built-in bank se takraav) approve nahi hoga.
   - har faisle par audit stamp: reviewedBy/At/Epoch + reviewLevel.

Credential sirf environment se (app.core.firebase_init) -- koi secret
file/chat mein nahi. Jahan credential hai (Render/owner env) wahi
chalega; bina credential ke saaf error, kuch nahi bigdega.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LEVELS = ("top", "medium", "light", "wrong")
REVIEWER = "pool-review-pipeline"


def effective_status(row: dict) -> str:
    status = row.get("reviewStatus")
    if status in ("approved", "rejected", "pending_review"):
        return status
    # Legacy AI rows bina reviewStatus ke quarantine mein hain.
    return "pending_review" if row.get("source") == "ai_generated" \
        else "legacy_unstamped"


def structural_problem(row: dict):
    from app.api.v1.endpoints.admin import _approval_problem
    return _approval_problem(row)


def analyze(rows: list[dict], bank_hashes: set[str]) -> dict:
    """rows: [{id, ...data}]. Ginati + khaami + duplicate, bina likhe."""
    from app.services import mock_bank

    by_status, by_subject, by_source = Counter(), Counter(), Counter()
    by_topic = Counter()
    problems = Counter()
    seen_hashes: dict[str, str] = {}
    duplicates = []
    for row in rows:
        by_status[effective_status(row)] += 1
        by_subject[str(row.get("subject"))] += 1
        by_source[str(row.get("source"))] += 1
        by_topic[f"{row.get('subject')}/{row.get('topic')}"] += 1
        problem = structural_problem(row)
        if problem:
            problems[problem] += 1
        subject, question = row.get("subject"), row.get("question")
        if isinstance(subject, str) and isinstance(question, str) \
                and question.strip():
            digest = mock_bank.content_hash(subject, question)
            if digest in bank_hashes:
                duplicates.append({"id": row["id"], "against": "bank"})
            elif digest in seen_hashes:
                duplicates.append(
                    {"id": row["id"], "against": seen_hashes[digest]})
            else:
                seen_hashes[digest] = row["id"]
    return {
        "total": len(rows),
        "byReviewStatus": dict(by_status),
        "bySubject": dict(by_subject),
        "bySource": dict(by_source),
        "byTopic": dict(sorted(by_topic.items())),
        "structuralProblems": dict(problems),
        "duplicates": duplicates,
        "duplicateCount": len(duplicates),
    }


def select_batch(rows: list[dict], size: int,
                 exclude_ids: set[str]) -> list[dict]:
    """Pending rows ka santulit batch: subject/topic ghuma-ghuma kar."""
    pending = [r for r in rows
               if effective_status(r) == "pending_review"
               and r["id"] not in exclude_ids]
    buckets: dict[str, list[dict]] = defaultdict(list)
    for row in sorted(pending, key=lambda r: r["id"]):
        buckets[f"{row.get('subject')}/{row.get('topic')}"].append(row)
    batch, keys = [], sorted(buckets)
    while len(batch) < size and any(buckets[k] for k in keys):
        for key in keys:
            if buckets[key] and len(batch) < size:
                batch.append(buckets[key].pop(0))
    return batch


def check_decision(row: dict, decision: dict,
                   duplicate_ids: set[str]):
    """-> (error|None, merged_row). Level ke niyam yahi bandhe hain."""
    level = decision.get("level")
    if level not in LEVELS:
        return f"level must be one of {LEVELS}", None
    verdict = decision.get("decision")
    if verdict not in ("approved", "rejected"):
        return "decision must be approved or rejected", None
    corrected = decision.get("corrected") or {}
    if not isinstance(corrected, dict):
        return "corrected must be an object", None
    allowed = {"answer_index", "explanation", "topic", "question",
               "options", "subject"}
    if set(corrected) - allowed:
        return f"corrected keys allowed: {sorted(allowed)}", None
    merged = {**row, **corrected}
    if verdict == "rejected":
        if not (decision.get("reason") or "").strip():
            return "reject ke liye reason lazmi hai", None
        return None, merged
    # approved
    if level == "wrong":
        return "wrong sawal approve nahi hoga; sahi karke level badlo", None
    if level == "light" and not corrected.get("question"):
        return "halka sawal upgrade (corrected.question) bina approve nahi", None
    if row["id"] in duplicate_ids and not corrected.get("question"):
        return "duplicate sawal approve nahi hoga", None
    problem = structural_problem(merged)
    if problem:
        return f"approve gate: {problem}", None
    return None, merged


def level_summary(decisions: list[dict]) -> dict:
    counts = Counter(d.get("level") for d in decisions)
    return {level: counts.get(level, 0) for level in LEVELS}


def _load_pool(db) -> list[dict]:
    return [{"id": doc.id, **(doc.to_dict() or {})}
            for doc in db.collection("questions").stream()]


def _bank_hashes() -> set[str]:
    from app.services import mock_bank
    return {mock_bank.content_hash(q["subject"], q["question"])
            for q in mock_bank.load_bank()}


def _db():
    from app.core.firebase_init import init_firebase
    from firebase_admin import firestore
    init_firebase()
    return firestore.client()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("report")
    export = sub.add_parser("export-batch")
    export.add_argument("--size", type=int, default=100)
    export.add_argument("--out", required=True)
    export.add_argument("--exclude", help="ids file, ek line mein ek id")
    apply_p = sub.add_parser("apply-decisions")
    apply_p.add_argument("--in", dest="infile", required=True)
    apply_p.add_argument("--apply", action="store_true",
                         help="asli mein likho; bina iske dry-run")
    args = parser.parse_args(argv)

    db = _db()
    rows = _load_pool(db)
    report = analyze(rows, _bank_hashes())

    if args.mode == "report":
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    if args.mode == "export-batch":
        exclude = set()
        if args.exclude:
            exclude = {line.strip() for line in
                       Path(args.exclude).read_text().splitlines()
                       if line.strip()}
        batch = select_batch(rows, args.size, exclude)
        fields = ("id", "subject", "topic", "question", "options",
                  "answer_index", "correctAnswer", "explanation",
                  "difficulty", "source")
        with open(args.out, "w", encoding="utf-8") as handle:
            for row in batch:
                handle.write(json.dumps(
                    {k: row.get(k) for k in fields},
                    ensure_ascii=False) + "\n")
        print(json.dumps({
            "exported": len(batch),
            "bySubject": dict(Counter(r.get("subject") for r in batch)),
            "poolTotal": report["total"],
            "pending": report["byReviewStatus"].get("pending_review", 0),
        }, indent=2))
        return 0

    # apply-decisions
    decisions = [json.loads(line) for line in
                 Path(args.infile).read_text(encoding="utf-8").splitlines()
                 if line.strip()]
    by_id = {row["id"]: row for row in rows}
    duplicate_ids = {d["id"] for d in report["duplicates"]}
    approved = rejected = 0
    errors = []
    for decision in decisions:
        row = by_id.get(decision.get("id"))
        if row is None:
            errors.append({"id": decision.get("id"),
                           "error": "pool mein nahi mila"})
            continue
        error, merged = check_decision(row, decision, duplicate_ids)
        if error:
            errors.append({"id": row["id"], "error": error})
            continue
        if args.apply:
            from firebase_admin import firestore
            update = {
                "reviewStatus": decision["decision"],
                "reviewLevel": decision["level"],
                "reviewedBy": REVIEWER,
                "reviewedAt": firestore.SERVER_TIMESTAMP,
                "reviewedAtEpoch": int(time.time()),
                "lastReviewAction": decision["decision"],
                "reviewReason": (
                    decision["reason"].strip()[:500]
                    if decision["decision"] == "rejected"
                    else firestore.DELETE_FIELD),
            }
            for key in ("answer_index", "explanation", "topic",
                        "question", "options", "subject"):
                if key in (decision.get("corrected") or {}):
                    update[key] = merged[key]
            db.collection("questions").document(row["id"]).set(
                update, merge=True)
        if decision["decision"] == "approved":
            approved += 1
        else:
            rejected += 1
    print(json.dumps({
        "mode": "apply" if args.apply else "dry-run",
        "decisions": len(decisions),
        "approved": approved, "rejected": rejected,
        "levels": level_summary(decisions),
        "errors": errors,
    }, indent=2, ensure_ascii=False))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
