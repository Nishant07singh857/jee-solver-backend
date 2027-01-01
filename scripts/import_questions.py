#!/usr/bin/env python3
"""Daily question intake from a file: roz 100 sawal, database tak.

Reads a JSON array (or JSONL) of questions, validates every row
the same way the admin import endpoint does -- JEE Main 2026
syllabus topic, 4 distinct options, exactly one answer key, and a
proper step-wise explanation ('Step 1:', 'Step 2:', 'Final
answer:', 'Common mistake:'): bina jawab+solution koi sawal
database mein nahi jaata. Valid rows land QUARANTINED as
``reviewStatus="pending_review"`` (deterministic content-hash id,
duplicates skipped) and serve only after admin approval
(GET /api/v1/admin/questions/review, bulk-review for the day's 100).

Dry-run by default: prints accepted/rejected/duplicate counts and
reasons, writes nothing. ``--apply`` writes. ``--expected-count
100`` reports honestly when the file is not a full day's intake.
No AI generation here: rows come from the owner/content pipeline.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def load_rows(path: str) -> list:
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        return []
    if text.startswith("["):
        rows = json.loads(text)
        if not isinstance(rows, list):
            raise ValueError("top level must be a JSON array")
        return rows
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def validate_rows(rows: list):
    """-> (valid, invalid[{index, reason}], duplicate_count)."""
    from app.api.v1.endpoints.questions import _content_hash, _generated_id
    from app.core.answer_format import explanation_format_problem
    from app.services import mock_bank

    valid, invalid, seen = [], [], set()
    duplicates = 0
    for index, item in enumerate(rows):
        def reject(reason):
            invalid.append({"index": index, "reason": reason})

        if not isinstance(item, dict):
            reject("row is not an object")
            continue
        subject = item.get("subject")
        if subject not in mock_bank.SYLLABUS_UNITS:
            reject("subject must be Physics/Chemistry/Maths")
            continue
        topic = (item.get("topic") or "").strip() \
            if isinstance(item.get("topic"), str) else ""
        if topic not in mock_bank.SYLLABUS_UNITS[subject]:
            reject("topic is not a JEE Main 2026 syllabus unit")
            continue
        question = item.get("question")
        if not isinstance(question, str) or not question.strip() \
                or len(question) > 5000:
            reject("question must be non-empty text (<=5000 chars)")
            continue
        options = item.get("options")
        if not isinstance(options, list) or len(options) != 4 or any(
                not isinstance(o, str) or not o.strip() or len(o) > 1000
                for o in options) \
                or len({o.strip() for o in options}) != 4:
            reject("options must be 4 distinct non-empty texts")
            continue
        options = [o.strip() for o in options]
        answer_index = item.get("answer_index")
        correct = item.get("correctAnswer")
        if (answer_index is None) == (correct is None):
            reject("give exactly one of answer_index or correctAnswer")
            continue
        if correct is not None:
            if not isinstance(correct, str) or correct.strip() not in options:
                reject("correctAnswer is not one of the options")
                continue
            answer_index = options.index(correct.strip())
        elif isinstance(answer_index, bool) \
                or not isinstance(answer_index, int) \
                or not (0 <= answer_index < 4):
            reject("answer_index must be an integer 0-3")
            continue
        explanation = item.get("explanation")
        if not isinstance(explanation, str) or not explanation.strip() \
                or len(explanation) > 10000:
            reject("explanation (solution) is required -- no question "
                   "enters the database without answer + solution")
            continue
        format_problem = explanation_format_problem(explanation)
        if format_problem:
            reject(format_problem)
            continue
        hint = item.get("hint")
        if hint is not None and (not isinstance(hint, str)
                                 or len(hint) > 2000):
            reject("hint must be text (<=2000 chars)")
            continue
        question = question.strip()
        content_hash = _content_hash(subject, question)
        if content_hash in seen:
            duplicates += 1
            continue
        seen.add(content_hash)
        valid.append({
            "id": _generated_id(subject, question),
            "subject": subject,
            "topic": topic,
            "question": question,
            "options": options,
            "answer_index": answer_index,
            "hint": (hint or "").strip() or None,
            "explanation": explanation.strip(),
            "difficulty": (item.get("difficulty") or "Medium")
            if isinstance(item.get("difficulty"), str) else "Medium",
        })
    return valid, invalid, duplicates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", help="JSON array or JSONL question file")
    parser.add_argument("--apply", action="store_true",
                        help="write quarantined rows (default: dry-run)")
    parser.add_argument("--expected-count", type=int, default=100,
                        help="expected intake size (default 100/day)")
    parser.add_argument("--source", default="daily_import",
                        help="provenance tag stored on each row")
    args = parser.parse_args()

    rows = load_rows(args.file)
    valid, invalid, duplicates = validate_rows(rows)
    print(f"received={len(rows)} valid={len(valid)} "
          f"invalid={len(invalid)} duplicates_in_file={duplicates}")
    for entry in invalid:
        print(f"  invalid[{entry['index']}]: {entry['reason']}")
    if len(rows) != args.expected_count:
        print(f"NOTE: file holds {len(rows)} rows, expected "
              f"{args.expected_count} for a full day's intake.")
    if not args.apply:
        print("Dry-run: nothing written. Re-run with --apply to "
              "import into the pending_review quarantine.")
        return 0 if valid else 1

    from dotenv import load_dotenv

    load_dotenv()
    from app.core.firebase_init import init_firebase

    init_firebase()
    from app.api.v1.endpoints.questions import enrich_and_save_questions

    saved = enrich_and_save_questions(valid, source=args.source) or 0
    print(f"imported={saved} already_pooled={len(valid) - saved} "
          "reviewStatus=pending_review")
    print("Next: admin review queue -> approve (bulk-review) -> "
          "approved rows serve from the database pool.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
