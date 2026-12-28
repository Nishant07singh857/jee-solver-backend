"""Server-side question bank, aligned to the JEE Main 2026 syllabus.

The bank is ``app/data/mock_question_bank.json``: 365 questions, of
which 362 are served (Physics 124, Chemistry 123, Maths 115 -- at
least 3 per JEE Main 2026 syllabus unit: 20 Physics + 20 Chemistry
+ 14 Maths units; daily verified rounds grow the bank). The remaining 3 cover topics removed from JEE Main
but retained in JEE Advanced (Carnot engine, radioactive decay
chain, SF6 hydrolysis); they carry ``syllabus="jee-advanced-only"``
and are never served by load_bank(). Legacy questions were
re-verified by re-solving on 2026-12-27 and the flawed ones fixed
or replaced; the rest are original questions written for the 2026
syllabus, including the verified daily round of 2026-12-27
(100 questions). Grow the bank only with reviewed questions.

``public_question`` strips the answer key (``correctAnswer`` /
``hint`` / ``explanation``) before a question is sent to a client.
The same served bank backs the mock (balanced 25/subject sample),
the diagnostic assessment (10/subject), battles and
``POST /questions/bank-quiz``. Honest limitation: the served 362
questions also ship in the frontend bundle
(``frontend/data/*Questions.json``, with answers) for offline
practice, so a determined user can look answers up there; scoring
and coin awards remain server-decided.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Optional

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
# FastAPI sync endpoints run in a threadpool: without a lock the
# first concurrent requests would each read+parse+validate the
# whole bank file. Double-checked locking keeps it exactly once.
_load_lock = threading.Lock()


def content_hash(subject: str, question: str) -> str:
    """Canonical dedupe key for a question (ek sach, ek formula).

    Every writer/reader that needs a question's identity -- pool
    import id, stored ``contentHash``, quiz dedupe, the dedupe
    migration -- uses this one function, so the same question can
    never hash two ways in two places.
    """
    normalized = re.sub(r"\s+", " ", question.strip().lower())
    return hashlib.sha256(
        f"{subject}\x00{normalized}".encode("utf-8")
    ).hexdigest()


def _load_all() -> list[dict]:
    """Load and validate the bank once; fail loudly on bad data.

    A question whose correctAnswer is not one of its options (or a
    duplicate id) would make server scoring wrong, so it is a startup
    error, not something to silently skip.
    """
    if _cache is not None:
        return _cache
    with _load_lock:
        if _cache is not None:
            return _cache
        return _load_all_locked()


def _load_all_locked() -> list[dict]:
    global _cache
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


# ---------- In-process indexes (built once with the bank) ----------
# Sawal load ka raasta har request par poori bank scan + dobara
# validate nahi karta: served list, id map, subject/topic/year
# slices aur normalized serving rows ek baar bante hain, phir har
# request sirf apna slice uthata hai. Indexes are derived caches;
# the JSON file above remains the one sach. They rebuild whenever
# _cache is replaced (tests point _BANK_PATH elsewhere and clear
# _cache), keyed by the identity of the loaded list.
_index_source: list[dict] | None = None
_index: dict = {}


def _clean(value, cap: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:cap] if value else None


def _normalized_row(entry: dict) -> Optional[dict]:
    """Serving row for a bank entry, exactly as the quiz paths
    validate it (same caps/defaults as questions._valid_bank_
    question, minus pool quarantine which bank rows never carry).
    Precomputed once so generate-quiz/bank-quiz do not re-validate
    and re-derive the answer index for every row on every request.
    """
    question = _clean(entry.get("question"), 5000)
    opts = entry.get("options")
    if question is None or not isinstance(opts, list) or len(opts) != 4:
        return None
    if any(_clean(o, 1000) is None for o in opts):
        return None
    options = [o.strip()[:1000] for o in opts]
    if len({o.lower() for o in options}) != 4:
        return None
    correct = _clean(entry.get("correctAnswer"), 1000)
    if correct is None or correct not in options:
        return None
    ai = options.index(correct)
    topic = (_clean(entry.get("topic"), 100) or "Mixed").replace("/", "-")
    return {
        "id": entry["id"],
        "subject": entry["subject"],
        "topic": topic,
        "difficulty": _clean(entry.get("difficulty"), 50) or "Medium",
        "question": question,
        "options": options,
        "answer_index": ai,
        "correctAnswer": options[ai],
        "hint": _clean(entry.get("hint"), 2000),
        "explanation": _clean(entry.get("explanation"), 10000),
    }


def _indexes() -> dict:
    global _index_source, _index
    questions = _load_all()
    if _index_source is questions:
        return _index
    with _load_lock:
        if _index_source is questions:
            return _index
        served = tuple(
            q for q in questions
            if q.get("syllabus", "jee-main-2026") != "jee-advanced-only"
        )
        by_subject: dict[str, list[dict]] = {}
        by_subject_topic: dict[tuple, list[dict]] = {}
        by_subject_year: dict[tuple, list[dict]] = {}
        for q in served:
            by_subject.setdefault(q["subject"], []).append(q)
            by_subject_topic.setdefault(
                (q["subject"], q.get("topic")), []
            ).append(q)
            by_subject_year.setdefault(
                (q["subject"], q.get("year")), []
            ).append(q)
        _index = {
            "served": served,
            # Includes flagged rows so attempts started before a
            # question was hidden can still be resumed/scored.
            "by_id": MappingProxyType({q["id"]: q for q in questions}),
            "served_by_id": {q["id"]: q for q in served},
            "by_subject": {k: tuple(v) for k, v in by_subject.items()},
            "by_subject_topic": {
                k: tuple(v) for k, v in by_subject_topic.items()
            },
            "by_subject_year": {
                k: tuple(v) for k, v in by_subject_year.items()
            },
            # id(entry) -> (entry, normalized row | None); the entry
            # reference is held so an id can never be recycled onto
            # a different dict while the index lives.
            "normalized": {
                id(q): (q, _normalized_row(q)) for q in served
            },
            # Answer index for every row (flagged included), so
            # offline-result scoring never re-derives it by
            # searching the options list per answer.
            "answer_index_by_id": {
                q["id"]: row["answer_index"]
                for q in questions
                if (row := _normalized_row(q)) is not None
            },
        }
        _index_source = questions
        return _index


def load_bank() -> list[dict]:
    """Served bank: JEE Main 2026 questions only.

    JEE-Advanced-only rows (topics removed from Main) stay in the
    file flagged, but are hidden from every serving path. Returns
    a fresh list (callers may shuffle/sample it) over the cached
    rows -- the file is read and validated once per process.
    """
    return list(_indexes()["served"])


def bank_by_id() -> Mapping[str, dict]:
    """All bank rows by id (flagged rows included), read-only.

    The map is built once and shared; MappingProxyType makes an
    accidental caller mutation fail loudly instead of poisoning
    the cache for every later request.
    """
    return _indexes()["by_id"]


def served_entry(question_id: str) -> Optional[dict]:
    """One served bank row by id, O(1); None if unknown/hidden."""
    return _indexes()["served_by_id"].get(question_id)


def bank_slice(subject: str, topic: Optional[str] = None,
               year: Optional[int] = None) -> tuple:
    """Served rows for a subject (optionally one topic/year).

    The prebuilt slice, no scan: topic and year are mutually
    exclusive filters on the quiz paths; if both are given the
    topic slice is filtered by year (small, exact).
    """
    index = _indexes()
    if topic is not None:
        rows = index["by_subject_topic"].get((subject, topic), ())
        if year is not None:
            rows = tuple(q for q in rows if q.get("year") == year)
        return rows
    if year is not None:
        return index["by_subject_year"].get((subject, year), ())
    return index["by_subject"].get(subject, ())


def cached_normalized_row(entry: dict) -> Optional[dict]:
    """Precomputed serving row (a copy) for a cached bank entry.

    Returns None when ``entry`` is not one of the cached rows (or
    the cached row does not validate); callers then run their own
    validation, so a substituted/custom bank behaves exactly as
    before. Identity-checked: a look-alike dict with the same id
    never receives another row's answer key.
    """
    hit = _indexes()["normalized"].get(id(entry))
    if hit is None or hit[0] is not entry or hit[1] is None:
        return None
    row = dict(hit[1])
    row["options"] = list(hit[1]["options"])
    return row


def correct_index(question_id: str) -> Optional[int]:
    """Precomputed answer index for any bank row, or None."""
    return _indexes()["answer_index_by_id"].get(question_id)


def pick_balanced(bank: list[dict], per_subject: int,
                  rng: random.Random | None = None) -> list[dict]:
    """Random sample with up to ``per_subject`` questions per subject."""
    rng = rng or random.SystemRandom()
    picked: list[dict] = []
    for subject in SYLLABUS_UNITS:
        pool = [q for q in bank if q["subject"] == subject]
        # Sample only what is served instead of shuffling the
        # whole subject pool on every mock/assessment start.
        picked.extend(
            rng.sample(pool, min(per_subject, len(pool)))
        )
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
