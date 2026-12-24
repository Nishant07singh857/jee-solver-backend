"""Server-side mock-test question bank.

The bank is ``app/data/mock_question_bank.json``: the existing
frontend question data (``frontend/data/*Questions.json``) copied
verbatim at P2 -- 29 questions in total (Physics 13, Chemistry 8,
Maths 8), NOT the 75 a full NTA paper has. No questions were invented
to reach a rounder number; the mock serves the whole bank and reports
its real size. Grow the bank only with reviewed questions.

``public_question`` strips the answer key (``correctAnswer`` /
``hint`` / ``explanation``) before a question is sent to a client;
the mock/start response never carries it, and it is revealed
per-question only in the submit response, after scoring. The same
bank also backs ``POST /questions/bank-quiz`` (practice built-in
bank mode): online, that flow is a server session scored by
quiz-submit, so its ``userProgress`` is server-verified like every
other quiz. Honest limitation (P2 QA, narrowed 2026-12-23): the
same 29 questions still ship in the frontend bundle
(``frontend/data/*Questions.json``, with answers) for offline
practice (offline-quiz, and built-in bank when offline/server
unreachable — client-scored, records no progress, awards no coins
or rewards), so a determined user can look mock/battle/assessment
answers up there. Battle, mock, assessment and online bank quizzes
are server-scored and scoring/coin awards remain server-decided
(daily coin cap included); closing the lookup hole entirely needs
a server-only question set — future work, not hidden.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_BANK_PATH = Path(__file__).resolve().parents[1] / "data" / "mock_question_bank.json"

_cache: list[dict] | None = None


def load_bank() -> list[dict]:
    """Load and validate the bank once; fail loudly on bad data.

    A question whose correctAnswer is not one of its options (or a
    duplicate id) would make server scoring wrong, so it is a startup
    error, not something to silently skip.
    """
    global _cache
    if _cache is not None:
        return _cache
    raw = json.loads(_BANK_PATH.read_text(encoding="utf-8"))
    questions = raw["questions"]
    if not isinstance(questions, list) or not questions:
        raise ValueError("Mock question bank is empty or malformed")
    seen_ids = set()
    for q in questions:
        if not isinstance(q, dict):
            raise ValueError("Mock question bank entry is not an object")
        qid = q.get("id")
        if not isinstance(qid, str) or not qid or len(qid) > 128:
            raise ValueError("Mock question has an invalid id")
        if qid in seen_ids:
            raise ValueError(f"Duplicate mock question id: {qid}")
        seen_ids.add(qid)
        if q.get("subject") not in ("Physics", "Chemistry", "Maths"):
            raise ValueError(f"Mock question {qid}: unknown subject")
        for field, cap in (("topic", 200), ("question", 5000),
                           ("hint", 2000), ("explanation", 10000)):
            value = q.get(field, "")
            if not isinstance(value, str) or len(value) > cap:
                raise ValueError(f"Mock question {qid}: invalid {field}")
        if not q.get("topic", "").strip() or not q.get("question", "").strip():
            raise ValueError(f"Mock question {qid}: blank topic/question")
        year = q.get("year")
        if isinstance(year, bool) or not isinstance(year, int) \
                or not (1900 <= year <= 2100):
            raise ValueError(f"Mock question {qid}: invalid year")
        options = q.get("options")
        if (
            not isinstance(options, list)
            or len(options) != 4
            or any(not isinstance(o, str) or not o.strip()
                   or len(o) > 1000 for o in options)
        ):
            raise ValueError(
                f"Mock question {qid} needs exactly 4 text options"
            )
        # Duplicate options (sweep H3) make index scoring unfair:
        # two identical correct options, only the first counted.
        if len({o.strip().lower() for o in options}) != 4:
            raise ValueError(
                f"Mock question {qid}: duplicate options are not allowed"
            )
        if q.get("correctAnswer") not in options:
            raise ValueError(
                f"Mock question {qid}: correctAnswer is not among its options"
            )
    logger.info("Mock question bank loaded: %d questions", len(questions))
    _cache = questions
    return questions


def bank_by_id() -> dict[str, dict]:
    return {q["id"]: q for q in load_bank()}


def public_question(question: dict, shuffled_options: list[str]) -> dict:
    """Client-safe view of a question: no answer key, no hint.

    ``shuffled_options`` is the per-attempt option order the server
    chose; the client answers by index into this list.
    """
    return {
        "id": question["id"],
        "subject": question["subject"],
        "topic": question["topic"],
        "question": question["question"],
        "options": shuffled_options,
    }
