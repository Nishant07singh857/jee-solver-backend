"""Server-side question bank, aligned to the JEE Main 2026 syllabus.

The bank is ``app/data/mock_question_bank.json``: 165 questions, of
which 162 are served (Physics 60, Chemistry 60, Maths 42 -- exactly
3 per JEE Main 2026 syllabus unit: 20 Physics + 20 Chemistry + 14
Maths units). The remaining 3 cover topics removed from JEE Main
but retained in JEE Advanced (Carnot engine, radioactive decay
chain, SF6 hydrolysis); they carry ``syllabus="jee-advanced-only"``
and are never served by load_bank(). Legacy questions were
re-verified by re-solving on 2026-12-27 and the flawed ones fixed
or replaced; the rest are original questions written for the 2026
syllabus. Grow the bank only with reviewed questions.

``public_question`` strips the answer key (``correctAnswer`` /
``hint`` / ``explanation``) before a question is sent to a client.
The same served bank backs the mock (balanced 25/subject sample),
the diagnostic assessment (10/subject), battles and
``POST /questions/bank-quiz``. Honest limitation: the served 162
questions also ship in the frontend bundle
(``frontend/data/*Questions.json``, with answers) for offline
practice, so a determined user can look answers up there; scoring
and coin awards remain server-decided.
"""

from __future__ import annotations

import json
import logging
import random
from pathlib import Path

logger = logging.getLogger(__name__)

_BANK_PATH = Path(__file__).resolve().parents[1] / "data" / "mock_question_bank.json"

# JEE Main 2026 (NTA) syllabus units -- the canonical chapter list.
# Every served bank question's topic must be one of these; chapters
# removed in the 2024 rationalisation (States of Matter, s-Block,
# Polymers, Chemistry in Everyday Life, Communication Systems,
# Mathematical Induction/Reasoning, ...) are deliberately absent.
SYLLABUS_UNITS: dict[str, list[str]] = {
    "Physics": [
        "Units and Measurements", "Kinematics", "Laws of Motion",
        "Work, Energy and Power", "Rotational Motion", "Gravitation",
        "Properties of Solids and Liquids", "Thermodynamics",
        "Kinetic Theory of Gases", "Oscillations and Waves",
        "Electrostatics", "Current Electricity",
        "Magnetic Effects of Current and Magnetism",
        "Electromagnetic Induction and Alternating Currents",
        "Electromagnetic Waves", "Optics",
        "Dual Nature of Matter and Radiation", "Atoms and Nuclei",
        "Electronic Devices", "Experimental Skills",
    ],
    "Chemistry": [
        "Some Basic Concepts in Chemistry", "Atomic Structure",
        "Chemical Bonding and Molecular Structure",
        "Chemical Thermodynamics", "Solutions", "Equilibrium",
        "Redox Reactions and Electrochemistry", "Chemical Kinetics",
        "Classification of Elements and Periodicity in Properties",
        "p-Block Elements", "d- and f-Block Elements",
        "Co-ordination Compounds",
        "Purification and Characterisation of Organic Compounds",
        "Some Basic Principles of Organic Chemistry", "Hydrocarbons",
        "Organic Compounds Containing Halogens",
        "Organic Compounds Containing Oxygen",
        "Organic Compounds Containing Nitrogen", "Biomolecules",
        "Principles Related to Practical Chemistry",
    ],
    "Maths": [
        "Sets, Relations and Functions",
        "Complex Numbers and Quadratic Equations",
        "Matrices and Determinants", "Permutations and Combinations",
        "Binomial Theorem and Its Simple Applications",
        "Sequence and Series",
        "Limit, Continuity and Differentiability", "Integral Calculus",
        "Differential Equations", "Co-ordinate Geometry",
        "Three-Dimensional Geometry", "Vector Algebra",
        "Statistics and Probability", "Trigonometry",
    ],
}

SYLLABUS_VALUES = ("jee-main-2026", "jee-advanced-only")


_cache: list[dict] | None = None


def _load_all() -> list[dict]:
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
        if q.get("topic") not in SYLLABUS_UNITS[q["subject"]]:
            raise ValueError(
                f"Mock question {qid}: topic {q.get('topic')!r} is not a "
                "JEE Main 2026 syllabus unit"
            )
        if q.get("syllabus", "jee-main-2026") not in SYLLABUS_VALUES:
            raise ValueError(f"Mock question {qid}: unknown syllabus flag")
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


def load_bank() -> list[dict]:
    """Served bank: JEE Main 2026 questions only.

    JEE-Advanced-only rows (topics removed from Main) stay in the
    file flagged, but are hidden from every serving path.
    """
    return [q for q in _load_all()
            if q.get("syllabus", "jee-main-2026") != "jee-advanced-only"]


def bank_by_id() -> dict[str, dict]:
    # Includes flagged rows so attempts started before a question was
    # hidden can still be resumed and scored honestly.
    return {q["id"]: q for q in _load_all()}


def pick_balanced(bank: list[dict], per_subject: int,
                  rng: random.Random | None = None) -> list[dict]:
    """Random sample with up to ``per_subject`` questions per subject."""
    rng = rng or random.SystemRandom()
    picked: list[dict] = []
    for subject in SYLLABUS_UNITS:
        pool = [q for q in bank if q["subject"] == subject]
        rng.shuffle(pool)
        picked.extend(pool[:per_subject])
    rng.shuffle(picked)
    return picked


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
