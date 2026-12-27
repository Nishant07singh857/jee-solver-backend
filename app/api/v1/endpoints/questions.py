import hashlib, json, os, random, re, logging, time, uuid
from datetime import datetime, timezone
from typing import Annotated, List, Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from app.core.rate_limit import (
    enforce_read_rate_limit,
    enforce_write_rate_limit,
)
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.services import mock_bank
from app.services.quiz_session_cap import enforce_quiz_session_cap
from app.core.firestore_txn import txn_get

# .env is loaded once in main.py before routers are imported.

# ---------- Logging ----------
# Configured centrally in main.py (request-id structured format).
logger = logging.getLogger("questions")

db = None
try:
    from firebase_admin import firestore

    try:
        db = firestore.client()
        logger.info("Firestore client ready")
    except Exception as e:
        logger.warning("Firestore unavailable at import: %s", type(e).__name__)
        db = None
except Exception as e:
    logger.warning("Firebase modules not loaded: %s", type(e).__name__)
    db = None

# ---------- Router ----------
router = APIRouter(tags=["questions"])

# ---------- Constants ----------
# JEE Main 2026 units (canonical list lives with the bank so the
# topic picker and the bank can never drift apart).
NTA_SYLLABUS: Dict[str, List[str]] = mock_bank.SYLLABUS_UNITS
BANK_QUIZ_MAX_QUESTIONS = 25

# ---------- Models ----------
# Input length caps: every client-supplied string is bounded so a single
# request cannot push an unbounded prompt (cost/DoS) at the LLM.
# Strict types + extra="forbid" (runtime F-4): "yes" is not a bool,
# "1" is not an int, and unknown fields (e.g. admin:true) are a 422
# instead of being silently ignored.
class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenerateRequest(_StrictModel):
    subject: str = Field(..., pattern=r"^(Physics|Chemistry|Maths)$")
    # Allowlist: an arbitrary mode string used to be reflected into
    # the quiz title and silently treated as a 10-question quiz.
    mode: str = Field(..., pattern=r"^(quick|topic|full|pyq|coaching)$")
    topic: Optional[str] = Field(default=None, max_length=200)

class ProgressRequest(_StrictModel):
    # No '/' — questionId is used as a Firestore map key / doc-id part.
    questionId: str = Field(..., min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")
    # Runtime F-1: the client's isCorrect claim is NEVER trusted for
    # progress. It is accepted (strictly typed) only so old clients
    # do not 422; scoring requires selectedIndex, verified against
    # the server question bank. Without selectedIndex this endpoint
    # is bookmark-only and records no attempt.
    isCorrect: Optional[StrictBool] = None
    selectedIndex: Optional[StrictInt] = Field(default=None, ge=0, le=10)
    isBookmarked: StrictBool = False
    # Optional: the current frontend does not send these yet; defaults
    # match the frontend's own fallbacks in quiz.js ('General'/'Unknown').
    subject: str = Field(
        default="General",
        pattern=r"^(Physics|Chemistry|Maths|General)$",
    )
    topic: str = Field(
        default="Unknown", min_length=1, max_length=100, pattern=r"^[^/]+$"
    )

class ExplanationRequest(_StrictModel):
    question: str = Field(..., min_length=1, max_length=5000)
    options: List[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=10)
    correctAnswer: Optional[str] = Field(default=None, max_length=2000)
    userAnswer: Optional[str] = Field(default="", max_length=2000)

class ChatRequest(_StrictModel):
    doubt: str = Field(default="", max_length=2000)
    question: str = Field(default="", max_length=5000)
    correctAnswer: str = Field(default="", max_length=2000)
    options: List[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=10)

class QuizAnswer(_StrictModel):
    questionId: str = Field(
        ..., min_length=1, max_length=200, pattern=r"^[^/]+$"
    )
    # Index into options exactly as generate-quiz returned them;
    # null (or omitting the question) means unattempted.
    selectedIndex: Optional[StrictInt] = Field(default=None, ge=0, le=10)


class OfflineResultRequest(_StrictModel):
    """Offline/local bank quiz history, server-verified (final sweep
    contract milan). Clients cannot create ``quizResults`` (rules:
    forge-proof), so a local-bank attempt is sent here once the
    device is back online: only bank question ids + selected
    indexes travel, the server re-scores against its own bank and
    writes the history record. No coins, no userProgress counters
    (repeatable local practice must not farm progress); the record
    is marked ``source: "offline"``. ``attemptId`` is a client UUID
    so a retry after a lost response is exactly-once."""

    attemptId: str = Field(
        ..., min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )
    answers: List[QuizAnswer] = Field(..., min_length=1, max_length=30)
    timeSpentSeconds: StrictInt = Field(default=0, ge=0, le=86400)


class BankQuizRequest(_StrictModel):
    """Built-in PYQ bank quiz (practice 'json' mode), server session.

    The bank itself lives server-side (``app/data/mock_question_bank
    .json``, the same reviewed questions the frontend bundles for
    offline practice). The client only names subject+year; it cannot
    supply questions or answers, so scoring/progress stay server-side
    exactly like generate-quiz.
    """

    subject: str = Field(..., pattern=r"^(Physics|Chemistry|Maths)$")
    year: StrictInt = Field(..., ge=1900, le=2100)


class QuizSubmitRequest(_StrictModel):
    sessionId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    answers: List[QuizAnswer] = Field(default_factory=list, max_length=100)


class QuizCheckRequest(_StrictModel):
    """Instant practice check: pehla jawab lock, turant feedback."""

    sessionId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    questionId: str = Field(
        ..., min_length=1, max_length=200, pattern=r"^[^/]+$"
    )
    selectedIndex: StrictInt = Field(..., ge=0, le=10)


# ---------- Helpers ----------
def _get_db():
    """Firestore client, resolved lazily.

    The module-level ``db`` is created at import time (after main.py has
    initialised Firebase); if that failed, retry here instead of
    silently pretending writes succeeded.
    """
    global db
    if db is None:
        try:
            db = firestore.client()
        except Exception as e:
            logger.error("Firestore unavailable: %s", type(e).__name__)
            db = None
    return db

# AI question generation is closed: this module serves reviewed
# database questions only. AI lives in JARVIS (mentor) and photo
# scanning (solutions/rag photo-solve) only; examiner is closed.

def _clean_text(value: Any, cap: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:cap] if value else None


def _normalize(items: List[Dict[str, Any]], subject: str, fallback_topic: Optional[str]) -> List[Dict[str, Any]]:
    """Validate LLM-generated questions before serving/storing them.

    Model output is untrusted: wrong types, oversized strings or a
    non-4 option list must be dropped here, not persisted into the
    shared questions pool for every other user.
    """
    cleaned = []
    for q in items:
        try:
            if not isinstance(q, dict):
                continue
            ai = q["answer_index"]
            if isinstance(ai, bool) or not isinstance(ai, int):
                continue
            opts = q["options"]
            if (
                not isinstance(opts, list)
                or len(opts) != 4
                or not (0 <= ai < len(opts))
                or any(_clean_text(o, 1000) is None for o in opts)
            ):
                continue
            question = _clean_text(q.get("question"), 5000)
            if question is None:
                continue
            # Duplicate options (incl. a duplicated correct option)
            # make scoring ambiguous -- drop the question (H3/H4).
            if len({o.strip().lower() for o in opts}) != 4:
                continue
            topic = _clean_text(q.get("topic"), 100) or fallback_topic or "Mixed"
            # Topic becomes part of a Firestore doc id in progress;
            # keep it doc-id safe.
            topic = re.sub(r"[/\x00-\x1f]", "-", topic).strip() or "Mixed"
            difficulty = _clean_text(q.get("difficulty"), 50) or "Medium"
            cleaned.append({
                "id": None,
                "subject": subject,
                "difficulty": difficulty,
                "topic": topic,
                "question": question,
                "options": [o.strip()[:1000] for o in opts],
                "answer_index": ai,
                "correctAnswer": opts[ai].strip()[:1000],
                "hint": _clean_text(q.get("hint"), 2000),
                "explanation": _clean_text(q.get("explanation"), 10000),
            })
        except Exception as e:
            logger.warning("Skipping malformed item: %s", type(e).__name__)
    return cleaned

def _content_hash(subject: str, question: str) -> str:
    """Stable dedupe key for a question (sweep H4).

    One canonical formula lives in mock_bank.content_hash; pool
    import, quiz dedupe and the dedupe migration all use it, so a
    question's identity can never hash two ways.
    """
    return mock_bank.content_hash(subject, question)


def _bank_serving_row(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalized serving row for a built-in bank entry.

    Fast path: the row precomputed when the bank was loaded (no
    re-validation per request). A substituted/custom entry misses
    the identity-checked cache and is validated exactly as before.
    """
    row = mock_bank.cached_normalized_row(entry)
    if row is not None:
        return row
    valid = _valid_bank_question(entry)
    if valid is None:
        return None
    valid["id"] = entry["id"]
    return valid


def _generated_id(subject: str, question: str) -> str:
    return f"q_{_content_hash(subject, question)[:32]}"


# ---------- Quiz sessions (runtime F-1: no answer key to client) ----------
# generate-quiz used to return answer_index/correctAnswer/explanation
# with every question, and record-progress trusted the client's
# isCorrect -- quiz integrity and progress analytics were
# client-asserted. Now the answer key lives only in a server-side
# session doc (quizSessions/{sessionId}, server-only collection):
#
#   POST /questions/generate-quiz
#     -> {sessionId, quizTitle, message, subject, mode, total,
#         expiresAtEpoch,
#         questions: [{id, question, options, subject, topic,
#                      difficulty}]}        // NO answer fields, id
#                                            // never null
#   POST /questions/quiz-submit {sessionId,
#         answers: [{questionId, selectedIndex|null}]}
#     -> {sessionId, alreadySubmitted, total, correct, incorrect,
#         unattempted, score, maxScore, accuracy,
#         results: [{questionId, subject, topic, selectedIndex,
#                    correctIndex, correctAnswer, isCorrect, hint,
#                    explanation}]}
#     Server scores, reveals the key only now, and updates
#     userProgress exactly once (repeat submit returns the stored
#     result with alreadySubmitted=true and writes nothing).
#     Someone else's / unknown session -> 404 (identical).
#     Expired session -> 410.
#
#   POST /questions/bank-quiz {subject, year}
#     -> same response shape as generate-quiz (mode "json"), served
#        from the server-side built-in PYQ bank
#        (app/data/mock_question_bank.json). This closes the local-
#        bank progress gap (QA 2026-12-23): the frontend's JSON mode
#        used to score on the client and record-progress could not
#        verify its ids, so userProgress never moved. Online, the
#        frontend now starts this session and quiz-submit scores it
#        against the server's own answer key; offline it stays
#        client-scored practice and claims no progress.
#
# Session answers are stored as a list (not a map) so question ids
# need no escaping. Expiry is enforced on submit; abandoned
# (in-progress) docs are left for a Firestore TTL policy on
# ``cleanupExpiresAt`` (owner deploy step, DEPLOYMENT.md). TTL must
# NEVER be put on ``expiresAt`` for session/attempt/battle
# collections: submitted/finished docs are history and must not be
# deleted by the abandoned-doc cleanup. Terminal transitions null
# BOTH fields, so even a mistaken expiresAt TTL cannot eat a
# submitted result (DB-02).

QUIZ_SESSION_TTL_SECONDS = 2 * 60 * 60  # 30-min quiz + generous slack

# Firestore hard limit is 1 MiB per document. Per-field caps alone
# do not bound the aggregate (30 questions x ~21k chars), so every
# embedded-questions/result/bookmark write is fitted to a budget
# well under the limit before it is stored (DB-08): explanations
# and hints truncate first, questions drop last, the write itself
# never fails on size.
MAX_DOC_BYTES = 900_000
SESSION_DOC_BUDGET_BYTES = 700_000


def _estimate_doc_bytes(payload: Any) -> int:
    """Rough serialized size (UTF-8 JSON) for budget checks."""
    try:
        return len(
            json.dumps(
                payload, ensure_ascii=False, default=str
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        return MAX_DOC_BYTES + 1


def _truncate_field(rows: List[Dict[str, Any]], field: str,
                    cap: Optional[int]) -> None:
    for row in rows:
        value = row.get(field)
        if isinstance(value, str) and (cap is None or len(value) > cap):
            row[field] = value[:cap] if cap else None


def _fit_questions_to_budget(
    questions: List[Dict[str, Any]],
    budget: int = SESSION_DOC_BUDGET_BYTES,
) -> List[Dict[str, Any]]:
    """Copies of ``questions`` fitted to an aggregate byte budget.

    Truncation order: explanation (2000 -> 500 -> None), then hint
    (500 -> None), then drop trailing questions (keeping at least
    one). Question/options/answer are never truncated -- scoring
    depends on them.
    """
    fitted = [dict(q) for q in questions]
    if _estimate_doc_bytes(fitted) <= budget:
        return fitted
    for field, cap in (
        ("explanation", 2000), ("explanation", 500),
        ("explanation", None), ("hint", 500), ("hint", None),
    ):
        _truncate_field(fitted, field, cap)
        if _estimate_doc_bytes(fitted) <= budget:
            return fitted
    while len(fitted) > 1 and _estimate_doc_bytes(fitted) > budget:
        fitted.pop()
    return fitted


def _fit_rows_to_budget(rows: List[Dict[str, Any]],
                        budget: int) -> List[Dict[str, Any]]:
    """Stored-result/snapshot rows fitted to ``budget`` bytes.

    Same truncation ladder as questions; rows are never dropped
    here (a stored result must keep every question's outcome).
    """
    fitted = [dict(r) for r in rows]
    if _estimate_doc_bytes(fitted) <= budget:
        return fitted
    for field, cap in (
        ("explanation", 2000), ("explanation", 500),
        ("explanation", None), ("hint", 500), ("hint", None),
    ):
        _truncate_field(fitted, field, cap)
        if _estimate_doc_bytes(fitted) <= budget:
            break
    return fitted


# ---------- userBookmarks: one canonical shape (DB-01) ----------
# Canonical value (every NEW write, backend and client): a details
# object {questionId, question, options, correctAnswer, hint,
# explanation, subject, topic, bookmarkedAtEpoch}; when the server
# cannot resolve details (unknown id) the object is minimal
# {questionId, bookmarkedAtEpoch}. Removal deletes the key.
# Legacy shapes still in stored docs -- ``true`` (old backend),
# ``false`` (old client remove), object with ``bookmarkedAt`` ISO
# string, question-text keys -- are read by _normalize_bookmarks
# below; nothing rewrites a whole legacy doc on toggle (that would
# race client writes), each key converges when it is next toggled.
BOOKMARK_LIMIT = 500
BOOKMARK_EXPLANATION_CAP = 2000
BOOKMARK_HINT_CAP = 500


def _bookmark_value(question_id: str,
                    question: Optional[Dict[str, Any]] = None) -> dict:
    """Canonical bookmark object for ``question_id``."""
    value: Dict[str, Any] = {
        "questionId": question_id,
        "bookmarkedAtEpoch": int(time.time()),
    }
    if question:
        value.update({
            "question": question.get("question"),
            "options": list(question.get("options") or []),
            "correctAnswer": question.get("correctAnswer"),
            "hint": (question.get("hint") or None)
                    and str(question["hint"])[:BOOKMARK_HINT_CAP],
            "explanation": (question.get("explanation") or None)
                           and str(question["explanation"])[
                               :BOOKMARK_EXPLANATION_CAP],
            "subject": question.get("subject"),
            "topic": question.get("topic"),
        })
    return value


def _normalize_bookmarks(data: Any) -> Dict[str, Optional[dict]]:
    """Dual-shape reader: stored map -> {key: details | None}.

    Object values pass through (details present); ``true`` means
    bookmarked with no stored details (None); ``false``/null/junk
    means not bookmarked and is omitted. Keys are returned as
    stored (legacy question-text keys included) -- callers that
    need ids use the value's questionId when present.
    """
    out: Dict[str, Optional[dict]] = {}
    if not isinstance(data, dict):
        return out
    for key, value in data.items():
        if value is True:
            out[key] = None
        elif isinstance(value, dict):
            out[key] = value
        # False / None / junk: not a bookmark.
    return out


def _valid_bank_question(q_data: Any, allow_quarantined: bool = False) -> Optional[Dict[str, Any]]:
    """Validate a stored DB question before serving it (runtime #9).

    Legacy/malformed rows (empty options, answer index out of range,
    blank question) used to be served verbatim and stranded the
    student on an unanswerable question. Returns a normalised
    internal dict (answer key included -- server-side only) or None.
    """
    if not isinstance(q_data, dict):
        return None
    # Quarantine (sweep H4): AI-generated pool rows are never served
    # to other users until reviewed/approved. Legacy ai_generated
    # rows without a review status are quarantined too.
    if not allow_quarantined and (
        q_data.get("reviewStatus") in ("pending_review", "rejected")
        or (
            q_data.get("source") == "ai_generated"
            and q_data.get("reviewStatus") != "approved"
        )
    ):
        return None
    question = _clean_text(q_data.get("question"), 5000)
    opts = q_data.get("options")
    if question is None or not isinstance(opts, list) or len(opts) != 4:
        return None
    if any(_clean_text(o, 1000) is None for o in opts):
        return None
    options = [o.strip()[:1000] for o in opts]
    if len({o.lower() for o in options}) != 4:
        return None
    ai = q_data.get("answer_index")
    if isinstance(ai, bool) or not isinstance(ai, int) or not (0 <= ai < 4):
        # Fall back to matching correctAnswer text (legacy rows).
        correct = _clean_text(q_data.get("correctAnswer"), 1000)
        if correct is None or correct not in options:
            return None
        ai = options.index(correct)
    subject = _clean_text(q_data.get("subject"), 50) or "General"
    if subject not in ("Physics", "Chemistry", "Maths", "General"):
        subject = "General"
    topic = _clean_text(q_data.get("topic"), 100) or "Mixed"
    if "/" in topic:
        topic = topic.replace("/", "-")
    return {
        "subject": subject,
        "topic": topic,
        "difficulty": _clean_text(q_data.get("difficulty"), 50) or "Medium",
        "question": question,
        "options": options,
        "answer_index": ai,
        "correctAnswer": options[ai],
        "hint": _clean_text(q_data.get("hint"), 2000),
        "explanation": _clean_text(q_data.get("explanation"), 10000),
    }


def _public_question(q: Dict[str, Any]) -> Dict[str, Any]:
    """Client-safe projection: id/question/options/meta, never the key."""
    return {
        "id": q["id"],
        "question": q["question"],
        "options": q["options"],
        "subject": q["subject"],
        "topic": q["topic"],
        "difficulty": q.get("difficulty") or "Medium",
        # Hint is a conceptual nudge, not the key; serving it makes
        # the quiz hint feature work for server quizzes too.
        "hint": q.get("hint"),
    }


# Pool fetch (DB-03): filter BEFORE limit, page with a cursor.
# The old query limited to target*3 docs first and dropped
# quarantined/malformed rows in memory, so a growing pending_review
# backlog silently pushed approved questions out of the window.
# Now: (1) approved rows via the (subject, reviewStatus, topic)
# composite index, paged until enough valid candidates or the scan
# cap; (2) only if still short of the target, a paged legacy scan
# (rows without reviewStatus that are not quarantined AI rows --
# _valid_bank_question decides) so pre-reviewStatus bank rows keep
# serving until a backfill stamps them approved. Both scans are
# cursor-paged and scan-capped; hitting a cap is logged, never
# silent. Projection: only the fields validation/serving needs.
#
# Read seema (Firestore bills per document read): a page never
# asks for more documents than the candidates still missing, so a
# 5-question quick quiz reads at most 15 approved docs -- not a
# fixed 90-doc page. If malformed/quarantined rows eat a page,
# the next page doubles (bounded by POOL_PAGE_SIZE) so a dirty
# pool still converges in a few round trips instead of many.
# The legacy supplement stops at the target (not target*3): it is
# a top-up, and every extra legacy page re-reads approved/pending
# docs the first query already saw. Once the owner has run the
# dedupe migration (it stamps reviewStatus on legacy rows) and
# verified no row lacks reviewStatus, QUESTION_POOL_LEGACY_SCAN=off
# removes that second query -- and its double reads -- entirely.
POOL_PAGE_SIZE = 90
POOL_MAX_SCAN = 900
_POOL_FIELDS = [
    "subject", "topic", "difficulty", "question", "options",
    "answer_index", "correctAnswer", "hint", "explanation",
    "reviewStatus", "source",
]


def _legacy_scan_enabled() -> bool:
    return os.environ.get(
        "QUESTION_POOL_LEGACY_SCAN", "on"
    ).strip().lower() not in ("off", "0", "false", "no")


def _pool_page(query, cursor, page_size: int):
    page_query = query.select(_POOL_FIELDS).limit(page_size)
    if cursor is not None:
        page_query = page_query.start_after(cursor)
    return list(page_query.stream())


def _scan_pool(query, absorb, candidates, goal: int,
               initial_page: Optional[int] = None) -> int:
    """Cursor-page ``query`` until ``goal`` candidates or exhausted.

    Returns documents scanned. Page size adapts to what is still
    missing (see the read-seema note above); the scan cap bounds
    a pathological pool and is the caller's to log. The legacy
    scan passes a full first page: its pool is expected dirty
    (pending rows interleaved), so round trips matter more than
    the handful of extra reads.
    """
    scanned = 0
    cursor = None
    page_size = min(
        POOL_PAGE_SIZE,
        initial_page or max(1, goal - len(candidates)),
    )
    while len(candidates) < goal and scanned < POOL_MAX_SCAN:
        page_size = min(page_size, POOL_MAX_SCAN - scanned)
        docs = _pool_page(query, cursor, page_size)
        if not docs:
            break
        scanned += len(docs)
        cursor = docs[-1]
        absorb(docs, goal)
        if len(docs) < page_size:
            break  # query exhausted
        # Full page but still short: some rows were invalid or
        # duplicates. Grow the next page so dirty pools converge
        # in O(log) round trips, never past the page cap.
        page_size = min(
            POOL_PAGE_SIZE,
            max(page_size * 2, goal - len(candidates)),
        )
    return scanned


def _fetch_pool_questions(client, subject: str,
                          topic: Optional[str],
                          target: int) -> List[Dict[str, Any]]:
    """Valid, deduped pool candidates for a quiz (up to target*3)."""
    want = target * 3
    candidates: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_hashes = set()

    def absorb(docs, goal: int) -> None:
        for doc in docs:
            if len(candidates) >= goal:
                return
            if doc.id in seen_ids:
                continue
            seen_ids.add(doc.id)
            valid = _valid_bank_question(doc.to_dict() or {})
            if valid is None:
                continue
            content_hash = _content_hash(subject, valid["question"])
            if content_hash in seen_hashes:
                continue
            seen_hashes.add(content_hash)
            valid["id"] = doc.id
            # Subject is the queried one even if the row is sloppy.
            valid["subject"] = subject
            candidates.append(valid)

    col = client.collection("questions")
    # (1) Approved rows first -- the quarantine filter is in the
    # query now, not after the limit.
    approved_query = (
        col.where("subject", "==", subject)
        .where("reviewStatus", "==", "approved")
    )
    if topic:
        approved_query = approved_query.where("topic", "==", topic)
    scanned = _scan_pool(approved_query, absorb, candidates, want)
    if scanned >= POOL_MAX_SCAN and len(candidates) < want:
        logger.warning(
            "pool approved scan cap hit subject=%s scanned=%d "
            "candidates=%d", subject, scanned, len(candidates),
        )

    # (2) Legacy supplement: rows with no reviewStatus (pre-
    # quarantine bank) are invisible to query (1). Page the plain
    # subject(/topic) query and let _valid_bank_question drop
    # quarantined/malformed rows; dedupe by id/hash above means
    # approved rows already collected are not double-counted.
    # Goal is the target only -- see the read-seema note above.
    if len(candidates) < target and _legacy_scan_enabled():
        legacy_query = col.where("subject", "==", subject)
        if topic:
            legacy_query = legacy_query.where("topic", "==", topic)
        scanned = _scan_pool(
            legacy_query, absorb, candidates, target,
            initial_page=POOL_PAGE_SIZE,
        )
        if scanned >= POOL_MAX_SCAN and len(candidates) < target:
            logger.warning(
                "pool legacy scan cap hit subject=%s scanned=%d "
                "candidates=%d target=%d",
                subject, scanned, len(candidates), target,
            )
    return candidates[:want]


def _progress_doc_id(uid: str, subject: str, topic: str) -> str:
    return f"{uid}_{subject}_{topic}"


def _apply_progress(transaction, client, uid: str,
                    per_topic: Dict[tuple, list]) -> None:
    """Increment userProgress per (subject, topic): [attempts, correct].

    Same doc shape the frontend maintains; Increment sentinels keep
    concurrent updates atomic. Caller runs this inside the same
    transaction that flips the session to submitted, so progress is
    applied exactly once per session.
    """
    for (subject, topic), (attempts, correct) in per_topic.items():
        ref = client.collection("userProgress").document(
            _progress_doc_id(uid, subject, topic)
        )
        transaction.set(
            ref,
            {
                "userId": uid,
                # Entity discriminator (DB-05): userProgress also
                # holds per-question revision docs (kind="revision",
                # client-written). New aggregate writes stamp the
                # kind so readers can query aggregates alone instead
                # of sharing one arbitrary cap with revision docs;
                # legacy docs without kind are recognised by shape
                # (analytics_service._is_topic_aggregate).
                "kind": "topic_aggregate",
                "subject": subject,
                "topic": topic,
                "totalAttempts": firestore.Increment(attempts),
                "correctAttempts": firestore.Increment(correct),
                "lastUpdated": firestore.SERVER_TIMESTAMP,
            },
            merge=True,
        )


def _stored_correct_answer(question: Dict[str, Any]):
    """Correct option text for a stored session question.

    Derived from the one sach (answer_index into options); the
    stored correctAnswer twin is only a legacy fallback for
    sessions written before the twin was dropped.
    """
    options = question.get("options") or []
    ai = question.get("answer_index")
    if isinstance(ai, int) and not isinstance(ai, bool) \
            and 0 <= ai < len(options):
        return options[ai]
    return question.get("correctAnswer")


def _run_quiz_transaction(client, work):
    @firestore.transactional
    def _wrapped(transaction):
        return work(transaction)

    return _wrapped(client.transaction())


def _create_quiz_session(client, uid: str, subject: str, mode: str,
                         questions: List[Dict[str, Any]]):
    """Persist a quiz session (answer key server-only); return
    (session_id, expires_at_epoch, fitted_questions). The fitted
    list is what was actually stored (doc-size budget, DB-08) --
    callers must serve exactly that, never the pre-fit list.
    Raises HTTPException(503) if the session cannot be stored --
    without storage there is no safe way to serve a quiz, so
    callers must not fall back to leaking the key.
    """
    session_id = uuid.uuid4().hex
    now = int(time.time())
    expires_at = now + QUIZ_SESSION_TTL_SECONDS
    questions = _fit_questions_to_budget(questions)
    # DB-20: bound abandoned in-progress sessions per user (oldest
    # expires first; never blocks creation -- see the helper).
    enforce_quiz_session_cap(client, uid, now=now)
    try:
        client.collection("quizSessions").document(session_id).set({
            "uid": uid,
            "subject": subject,
            "mode": mode,
            "status": "in_progress",
            # DB-11 (partial, safe direction): new docs stamp their
            # shape version; readers ignore it until a migration
            # needs it. No rename/split without measurement.
            "schemaVersion": 1,
            "createdAtEpoch": now,
            "expiresAtEpoch": expires_at,
            # Abandoned-doc cleanup ONLY (DB-02): TTL goes on
            # cleanupExpiresAt only (ek sach): no expiresAt twin.
            # Nulled on submit so a submitted session is never
            # deleted by cleanup.
            "cleanupExpiresAt": datetime.fromtimestamp(
                expires_at, timezone.utc
            ),
            # Full questions incl. key -- server-only collection
            # (firestore.rules default-denies quizSessions). Ek
            # sach: answer_index only; correctAnswer text is
            # derived from options on read, never stored as a
            # second copy that can disagree.
            "questions": [
                {
                    "id": q["id"],
                    "subject": q["subject"],
                    "topic": q["topic"],
                    "difficulty": q.get("difficulty") or "Medium",
                    "question": q["question"],
                    "options": q["options"],
                    "answer_index": q["answer_index"],
                    "hint": q.get("hint"),
                    "explanation": q.get("explanation"),
                }
                for q in questions
            ],
        })
    except Exception:
        logger.exception("Failed to store quiz session")
        raise HTTPException(
            status_code=503,
            detail="Could not start the quiz right now. Please try again.",
        ) from None
    return session_id, expires_at, questions


# ---------- Background Task ----------
def enrich_and_save_questions(questions: List[Dict[str, Any]], source: str = "admin_import"):
    """Save imported questions to the pool QUARANTINED.

    Sweep H4: AI output used to enter the shared pool immediately and
    be served to every user with no review, dedupe or provenance.
    Now each row is stored with reviewStatus="pending_review" (the
    pool reader refuses unapproved ai_generated rows), a content
    hash, and a deterministic id derived from that hash -- the same
    question generated twice maps to the same document instead of
    duplicating. An already-approved row is never downgraded.
    Approval is an owner/admin action via the admin panel API
    (GET /api/v1/admin/questions/review, then POST
    /api/v1/admin/questions/{id}/approve|reject, which flips
    reviewStatus and stamps the audit fields); until then the
    question serves only the session that generated it.
    """
    client = _get_db()
    if not client:
        logger.warning("DB not connected, skipping background save")
        return
    col = client.collection("questions")
    saved = 0
    for q in questions:
        try:
            content_hash = _content_hash(q["subject"], q["question"])
            doc_id = q.get("id") or f"q_{content_hash[:32]}"
            doc_ref = col.document(doc_id)
            # Existence check only: field mask keeps the read tiny
            # (the stored row carries the full question payload).
            existing = doc_ref.get(field_paths=["reviewStatus"])
            if existing.exists:
                # Dedupe: identical content already pooled (approved
                # or pending) -- keep the existing row untouched.
                continue
            # Canonical pool schema (ek sach): answer_index is the
            # only stored key; correctAnswer is derived on read,
            # never stored as a second copy that can disagree. The
            # document id is the id -- no duplicate "id" field.
            record = {
                "subject": q["subject"],
                "topic": q.get("topic") or "Mixed",
                "question": q["question"],
                "options": q["options"],
                "answer_index": q["answer_index"],
                "hint": q.get("hint"),
                "explanation": q.get("explanation"),
                "difficulty": q.get("difficulty") or "Medium",
                "source": source,
                "reviewStatus": "pending_review",
                "contentHash": content_hash,
                "generatedAtEpoch": int(time.time()),
                "createdAt": firestore.SERVER_TIMESTAMP,
            }
            doc_ref.set(record)
            saved += 1
        except Exception as e:
            logger.error("Failed to process question for DB: %s", type(e).__name__)
    logger.info(
        "Saved %d/%d imported questions to quarantined pool",
        saved, len(questions),
    )
    return saved

# ---------- Endpoints ----------
@router.get("/topics")
def list_topics(
    subject: str = Query(..., pattern="^(Physics|Chemistry|Maths)$"),
    current_user: dict = Depends(enforce_read_rate_limit),
):
    # Static syllabus data, identical for every caller (L16): the one
    # authenticated response allowed a Cache-Control. ``private``
    # because the route requires a token -- browser cache only, never
    # a shared/CDN cache. Syllabus changes ship with a deploy, so a
    # 1-hour TTL needs no invalidation hook. The middleware keeps
    # this header only for this allowlisted path (main.py).
    return JSONResponse(
        content={"subject": subject,
                 "topics": NTA_SYLLABUS.get(subject, [])},
        headers={"Cache-Control": "private, max-age=3600"},
    )

@router.post("/generate-quiz")
def generate_quiz(req: GenerateRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Database quiz as a server-side session (no answer key sent).

    AI question generation is closed (owner decision): AI is only
    for JARVIS (mentor) and photo scanning. Questions load from the
    database only -- the reviewed Firestore pool (approved rows)
    first, topped up from the built-in reviewed bank. If the
    database holds fewer than the mode target, the honest partial
    set is served and ``message`` says so; nothing is invented.
    ``pyq`` serves real built-in bank questions of that year.
    ``coaching`` keeps the old Start Practice option working the
    same way for the student, but the paper is a 25-question modal
    set drawn from the subject's reviewed database questions
    (approved Firestore pool first, built-in bank top-up) -- no AI
    generation and no claim that it is any coaching institute's
    paper. The legacy ``topic="coaching_<name>"`` value is accepted
    for compatibility and ignored: it never filters the set and is
    never reflected in the title or message.

    Response contract: {sessionId, quizTitle, message, subject,
    mode, total, expiresAtEpoch, questions: [{id, question,
    options, subject, topic, difficulty, hint}]} -- no answer key.
    Score via POST /questions/quiz-submit with the sessionId.
    """
    subject = req.subject
    mode = req.mode
    uid = current_user["uid"]

    year = None
    if mode == "coaching":
        # Legacy frontend payload: topic="coaching_<institute>".
        # Validate its shape, then ignore the value entirely -- the
        # modal set comes from the subject database, and no
        # institute name is claimed or reflected back.
        coaching_topic = (req.topic or "").strip()
        if coaching_topic and coaching_topic != "random" and not (
            re.fullmatch(
                r"coaching_[A-Za-z0-9][A-Za-z0-9 _&.'()-]{0,80}",
                coaching_topic,
            )
        ):
            raise HTTPException(status_code=400, detail="Invalid topic")
    elif mode == "pyq":
        match = re.fullmatch(r"pyq_(\d{4})", (req.topic or "").strip())
        if not match or not (1900 <= int(match.group(1)) <= 2100):
            raise HTTPException(
                status_code=400,
                detail="PYQ mode needs a topic like pyq_2024.",
            )
        year = int(match.group(1))
    elif req.topic and req.topic != "random":
        if not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9 &(),.'/-]{0,99}", req.topic.strip()
        ):
            raise HTTPException(status_code=400, detail="Invalid topic")

    # Coaching modal paper = one subject paper, 25 questions.
    target = (
        5 if mode == "quick"
        else 30 if mode == "full"
        else 25 if mode == "coaching"
        else 10
    )
    topic = (
        req.topic.strip()
        if mode == "topic" and req.topic and req.topic != "random"
        else None
    )

    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Quiz storage is temporarily unavailable. "
                   "Please try again later.",
        )

    out: List[Dict[str, Any]] = []
    seen_hashes = set()

    def absorb(rows):
        for q in rows:
            if len(out) >= target:
                return
            h = _content_hash(subject, q["question"])
            if h in seen_hashes:
                continue
            seen_hashes.add(h)
            out.append(q)

    # 1. Reviewed Firestore pool (approved rows; legacy rows only
    #    when they are not quarantined -- _valid_bank_question).
    try:
        pool = _fetch_pool_questions(client, subject, topic, target)
        random.SystemRandom().shuffle(pool)
        absorb(pool)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error fetching questions from DB: %s", type(e).__name__)

    # 2. Built-in reviewed bank top-up (same database of record the
    #    mock/assessment/battle/bank-quiz paths serve).
    if len(out) < target:
        try:
            bank_rows = []
            for entry in mock_bank.load_bank():
                if entry.get("subject") != subject:
                    continue
                if year is not None and entry.get("year") != year:
                    continue
                if topic and entry.get("topic") != topic:
                    continue
                # Precomputed normalized row: no per-request
                # re-validation of the whole subject slice.
                valid = _bank_serving_row(entry)
                if valid is None:
                    continue
                valid["subject"] = subject
                bank_rows.append(valid)
            random.SystemRandom().shuffle(bank_rows)
            absorb(bank_rows)
        except Exception:
            logger.exception("Built-in bank top-up failed")

    if not out:
        raise HTTPException(
            status_code=404,
            detail=(
                "No reviewed questions in the database for this "
                "selection yet. Try another topic or subject."
            ),
        )

    session_id, expires_at, out = _create_quiz_session(
        client, uid, subject, mode, out
    )
    title = (
        f"{subject} - {year} Bank Questions"
        if mode == "pyq"
        else f"{subject} - Modal Paper Practice"
        if mode == "coaching"
        else f"{subject} - {topic} Practice"
        if topic
        else f"{subject} - {mode.title()} Practice"
    )
    if mode == "coaching":
        message = (
            f"Loaded {len(out)} reviewed questions from the "
            "question bank database for this modal paper."
            if len(out) >= target
            else f"Loaded {len(out)} reviewed questions from the "
                 "question bank database for this modal paper -- "
                 "that is all the database holds for this subject "
                 "right now."
        )
    else:
        message = (
            f"Loaded {len(out)} reviewed questions from the question "
            "bank database."
            if len(out) >= target
            else f"Loaded {len(out)} reviewed questions from the "
                 "question bank database -- that is all the database "
                 "holds for this selection right now."
        )
    return {
        "sessionId": session_id,
        "subject": subject,
        "mode": mode,
        "total": len(out),
        "expiresAtEpoch": expires_at,
        "questions": [_public_question(q) for q in out],
        "quizTitle": title,
        "message": message,
    }


@router.post("/bank-quiz")
def bank_quiz(req: BankQuizRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Start a built-in PYQ bank quiz as a server-side session.

    Body: {subject, year}. Response is the generate-quiz contract
    ({sessionId, subject, mode:"json", total, expiresAtEpoch,
    questions:[{id, question, options, subject, topic, difficulty}],
    quizTitle, message}) -- no answer key, ids are the bank's own.
    Score via POST /questions/quiz-submit, which updates
    userProgress exactly once from the server's answer key; the
    client never supplies questions, answers or correctness, so
    progress cannot be farmed by asserting isCorrect.

    No bank questions for that subject+year -> 404 (nothing served,
    no session created). Storage/bank unavailable -> 503.
    """
    uid = current_user["uid"]
    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Quiz storage is temporarily unavailable. "
                   "Please try again later.",
        )
    try:
        # Prebuilt (subject, year) slice: no whole-bank scan.
        bank = mock_bank.bank_slice(req.subject, year=req.year)
    except Exception:
        logger.exception("Built-in question bank unavailable")
        raise HTTPException(
            status_code=503,
            detail="The built-in question bank is temporarily "
                   "unavailable. Please try again later.",
        ) from None

    out: List[Dict[str, Any]] = []
    for entry in bank:
        valid = _bank_serving_row(entry)
        if valid is None:
            # The bank already validates at load; this is
            # belt-and-braces so a malformed row can never be
            # served or scored.
            logger.warning(
                "Skipping malformed built-in bank question %s",
                entry.get("id"),
            )
            continue
        valid["subject"] = req.subject
        out.append(valid)

    if not out:
        raise HTTPException(
            status_code=404,
            detail=(
                f"No built-in bank questions for {req.subject} "
                f"{req.year} yet. Try another year."
            ),
        )

    # One sitting is at most 25 questions (a subject paper); larger
    # sets (the 2026 syllabus set) are sampled so repeat sittings
    # cover different questions instead of one 50-question marathon.
    if len(out) > BANK_QUIZ_MAX_QUESTIONS:
        out = random.SystemRandom().sample(out, BANK_QUIZ_MAX_QUESTIONS)

    session_id, expires_at, out = _create_quiz_session(
        client, uid, req.subject, "json", out
    )
    return {
        "sessionId": session_id,
        "subject": req.subject,
        "mode": "json",
        "total": len(out),
        "expiresAtEpoch": expires_at,
        "questions": [_public_question(q) for q in out],
        "quizTitle": (
            f"{req.subject} — {req.year} set (Built-in Bank)"
        ),
        "message": "Quiz started from the built-in bank!",
    }


@router.post("/generate-explanation")
def generate_explanation(payload: ExplanationRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Closed: explanations ship with reviewed bank questions.

    AI explanation generation is retired (AI is only for JARVIS
    and photo scanning); every served question already carries a
    reviewed explanation revealed after answering.
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "AI explanation generation is closed. Reviewed "
            "explanations are shown after you answer each "
            "question-bank question."
        ),
    )


@router.post("/quiz-check")
def quiz_check(req: QuizCheckRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Instant practice feedback: first answer locks, turant result.

    Practice/learning flow ke liye: jawab chunte hi sahi/galat,
    sahi jawab aur solution milta hai. Pehla check session me lock
    ho jata hai -- dobara check (dusra option bhi) wahi locked
    result deta hai, aur quiz-submit unhi locked jawabon se score
    karta hai, isliye reveal ke baad jawab badal kar score nahi
    badhaya ja sakta. Progress/coins yahan NAHI badhte; woh sirf
    quiz-submit par ek baar hota hai. Timed mock/assessment is
    endpoint ka istemal nahi karte (alag collections/flows).
    Unknown/dusre ka session -> 404, expired -> 410, submitted
    session par check -> 409 (result pehle se reveal hai).
    """
    uid = current_user["uid"]
    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Quiz storage is temporarily unavailable. "
                   "Please try again later.",
        )
    session_ref = client.collection("quizSessions").document(req.sessionId)

    def work(transaction):
        doc = txn_get(transaction, session_ref)
        session = (doc.to_dict() or {}) if doc.exists else {}
        if not doc.exists or session.get("uid") != uid:
            raise HTTPException(
                status_code=404, detail="Quiz session not found."
            )
        if session.get("status") == "submitted":
            raise HTTPException(
                status_code=409,
                detail="This quiz is already submitted.",
            )
        try:
            expires_at = int(session.get("expiresAtEpoch", 0))
        except (TypeError, ValueError):
            expires_at = 0
        if int(time.time()) > expires_at:
            raise HTTPException(
                status_code=410,
                detail="This quiz session has expired. Start a new quiz.",
            )
        questions = session.get("questions") or []
        question = next(
            (q for q in questions if q.get("id") == req.questionId), None
        )
        if question is None:
            raise HTTPException(
                status_code=400,
                detail="Question is not in this quiz.",
            )
        locked = list(session.get("lockedChecks") or [])
        for row in locked:
            if row.get("questionId") == req.questionId:
                return {**row, "alreadyChecked": True}
        options = question.get("options") or []
        if not (0 <= req.selectedIndex < len(options)):
            raise HTTPException(
                status_code=400,
                detail="Selected option index is out of range.",
            )
        correct_index = question.get("answer_index")
        row = {
            "questionId": req.questionId,
            "selectedIndex": req.selectedIndex,
            "correctIndex": correct_index,
            "correctAnswer": _stored_correct_answer(question),
            "isCorrect": req.selectedIndex == correct_index,
            "explanation": question.get("explanation"),
            "hint": question.get("hint"),
            "checkedAtEpoch": int(time.time()),
        }
        locked.append(row)
        transaction.set(
            session_ref, {"lockedChecks": locked}, merge=True
        )
        return {**row, "alreadyChecked": False}

    try:
        return _run_quiz_transaction(client, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("quiz check failed")
        raise HTTPException(
            status_code=503,
            detail="Could not check the answer. Please try again later.",
        ) from None


@router.post("/quiz-submit")
def quiz_submit(req: QuizSubmitRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Score a quiz session server-side; reveal the key only now.

    Body: {sessionId, answers: [{questionId, selectedIndex|null}]}.
    Unattempted = null or omitted. Response: {sessionId,
    alreadySubmitted, total, correct, incorrect, unattempted, score
    (= correct count), maxScore, accuracy, results: [{questionId,
    subject, topic, selectedIndex, correctIndex, correctAnswer,
    isCorrect, hint, explanation}]}.

    userProgress is updated in the same transaction that marks the
    session submitted -- exactly once. A repeat submit returns the
    stored result (alreadySubmitted=true) and changes nothing, so
    refresh/double-tap cannot double-count progress (runtime flow 3).
    Unknown or someone else's session -> 404 (identical, no probing);
    expired -> 410; unknown/duplicate question or bad index -> 400.
    """
    uid = current_user["uid"]
    answers: Dict[str, Optional[int]] = {}
    for answer in req.answers:
        if answer.questionId in answers:
            raise HTTPException(
                status_code=400,
                detail="Duplicate answer for the same question.",
            )
        answers[answer.questionId] = answer.selectedIndex

    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Quiz storage is temporarily unavailable. "
                   "Please try again later.",
        )
    session_ref = client.collection("quizSessions").document(req.sessionId)

    def work(transaction):
        doc = txn_get(transaction, session_ref)
        session = (doc.to_dict() or {}) if doc.exists else {}
        if not doc.exists or session.get("uid") != uid:
            raise HTTPException(
                status_code=404, detail="Quiz session not found."
            )
        if session.get("status") == "submitted":
            stored = dict(session.get("result") or {})
            stored["alreadySubmitted"] = True
            return stored
        try:
            expires_at = int(session.get("expiresAtEpoch", 0))
        except (TypeError, ValueError):
            expires_at = 0
        if int(time.time()) > expires_at:
            raise HTTPException(
                status_code=410,
                detail="This quiz session has expired. Start a new quiz.",
            )

        questions = session.get("questions") or []
        known_ids = {q.get("id") for q in questions}
        # Instant-check par lock hue jawab final hain: reveal ke
        # baad client dusra index bheje toh bhi locked hi score hoga.
        for row in session.get("lockedChecks") or []:
            if row.get("questionId") in known_ids:
                answers[row["questionId"]] = row.get("selectedIndex")
        if set(answers) - known_ids:
            raise HTTPException(
                status_code=400,
                detail="Answers contain questions that are not in this quiz.",
            )

        correct = incorrect = unattempted = 0
        results = []
        per_topic: Dict[tuple, list] = {}
        for q in questions:
            selected = answers.get(q["id"])
            options = q.get("options") or []
            if selected is not None and not (0 <= selected < len(options)):
                raise HTTPException(
                    status_code=400,
                    detail="Selected option index is out of range.",
                )
            correct_index = q.get("answer_index")
            if selected is None:
                unattempted += 1
                is_correct = False
            elif selected == correct_index:
                correct += 1
                is_correct = True
            else:
                incorrect += 1
                is_correct = False
            # Unattempted questions do not count as attempts in
            # userProgress (accuracy would be punished for skipping,
            # and the old client path only recorded answered ones).
            if selected is not None:
                key = (q.get("subject") or "General",
                       q.get("topic") or "Mixed")
                bucket = per_topic.setdefault(key, [0, 0])
                bucket[0] += 1
                bucket[1] += 1 if is_correct else 0
            results.append({
                "questionId": q["id"],
                "subject": q.get("subject"),
                "topic": q.get("topic"),
                "selectedIndex": selected,
                "correctIndex": correct_index,
                "correctAnswer": _stored_correct_answer(q),
                "isCorrect": is_correct,
                "hint": q.get("hint"),
                "explanation": q.get("explanation"),
            })

        total = len(results)
        result = {
            "sessionId": req.sessionId,
            "alreadySubmitted": False,
            "total": total,
            "correct": correct,
            "incorrect": incorrect,
            "unattempted": unattempted,
            "score": correct,
            "maxScore": total,
            "accuracy": (
                round(correct / total * 100, 1) if total else None
            ),
            "results": results,
        }
        _apply_progress(transaction, client, uid, per_topic)
        # Doc-size budget (DB-08): the session doc already embeds
        # the full questions; the stored result must fit in what
        # is left of the 1 MiB limit. The response keeps full
        # explanations -- only the stored copy truncates.
        stored_result = dict(result)
        stored_result["results"] = _fit_rows_to_budget(
            results,
            max(50_000, MAX_DOC_BYTES
                - _estimate_doc_bytes(questions) - 10_000),
        )
        snapshot = _fit_rows_to_budget(
            [
                {
                    "questionId": q.get("id"),
                    "question": q.get("question"),
                    "userAnswer": (
                        (q.get("options") or [])[r["selectedIndex"]]
                        if r["selectedIndex"] is not None
                        and r["selectedIndex"]
                        < len(q.get("options") or [])
                        else None
                    ),
                    "correctAnswer": r["correctAnswer"],
                    "isCorrect": r["isCorrect"],
                    "options": q.get("options") or [],
                    "explanation": r["explanation"],
                    "hint": r["hint"],
                    "subject": r["subject"],
                    "topic": r["topic"],
                }
                for q, r in zip(questions, results)
            ],
            SESSION_DOC_BUDGET_BYTES,
        )
        # Server-written quizResults (features/quality H2): every
        # server quiz now lands in progress/results/dashboard data,
        # written by the server from its own scoring -- clients can
        # no longer create quizResults at all (firestore.rules), so
        # analytics cannot be forged. Deterministic id + same
        # transaction = exactly once.
        now_epoch = int(time.time())
        transaction.set(
            client.collection("quizResults").document(
                f"qr_{req.sessionId}"
            ),
            {
                "userId": uid,
                "quizTitle": (
                    f"{session.get('subject', 'General')} - "
                    f"{session.get('mode', 'quiz')} Practice"
                ),
                "totalQuestions": total,
                "correctAnswers": correct,
                "accuracy": result["accuracy"] or 0,
                "timeSpent": 0,
                "completedAt": datetime.fromtimestamp(
                    now_epoch, timezone.utc
                ),
                "completedAtEpoch": now_epoch,
                "startedAt": datetime.fromtimestamp(
                    int(session.get("createdAtEpoch") or now_epoch)
                    if str(session.get("createdAtEpoch") or "").isdigit()
                    else now_epoch,
                    timezone.utc,
                ),
                "subject": session.get("subject") or "General",
                "difficulty": session.get("mode") or "quiz",
                "source": "server",
                "questions": snapshot,
            },
        )
        transaction.set(
            session_ref,
            {
                "status": "submitted",
                "submittedAtEpoch": int(time.time()),
                "result": stored_result,
                # Terminal state (DB-02): a submitted session is
                # history, never abandoned-doc cleanup fodder.
                "expiresAt": firestore.DELETE_FIELD,
                "cleanupExpiresAt": None,
            },
            merge=True,
        )
        return result

    try:
        return _run_quiz_transaction(client, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("quiz submit failed")
        raise HTTPException(
            status_code=503,
            detail="Could not submit the quiz. Please try again later.",
        ) from None


@router.post("/offline-result")
def offline_result(req: OfflineResultRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Record an offline/local bank attempt in quizResults, once.

    Server re-scores from the built-in bank; unknown/duplicate ids
    or bad indexes are 400 and nothing is written. Repeat of the
    same attemptId returns the stored summary with
    alreadyRecorded=true and writes nothing new.
    """
    uid = current_user["uid"]
    bank = mock_bank.bank_by_id()
    seen = set()
    rows = []
    correct = 0
    subjects = set()
    for answer in req.answers:
        if answer.questionId in seen:
            raise HTTPException(
                status_code=400,
                detail="Duplicate answer for the same question.",
            )
        seen.add(answer.questionId)
        q = bank.get(answer.questionId)
        if q is None:
            raise HTTPException(
                status_code=400,
                detail="Offline result contains a question that is "
                       "not in the built-in bank.",
            )
        options = q.get("options") or []
        selected = answer.selectedIndex
        if selected is not None and not (0 <= selected < len(options)):
            raise HTTPException(
                status_code=400,
                detail="Selected option index is out of range.",
            )
        # Precomputed at bank load; options.index is only a
        # fallback for a row the index could not normalize.
        correct_index = mock_bank.correct_index(answer.questionId)
        if correct_index is None:
            correct_index = options.index(q["correctAnswer"])
        is_correct = selected is not None and selected == correct_index
        correct += 1 if is_correct else 0
        subjects.add(q.get("subject") or "General")
        rows.append({
            "questionId": answer.questionId,
            "question": q.get("question"),
            "userAnswer": options[selected] if selected is not None else None,
            "correctAnswer": q.get("correctAnswer"),
            "isCorrect": is_correct,
            "options": options,
            "explanation": q.get("explanation"),
            "hint": q.get("hint"),
            "subject": q.get("subject"),
            "topic": q.get("topic"),
        })
    total = len(rows)
    subject = subjects.pop() if len(subjects) == 1 else "General"
    summary = {
        "alreadyRecorded": False,
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total * 100, 1) if total else 0,
        "source": "offline",
    }
    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Quiz storage is temporarily unavailable. "
                   "Please try again later.",
        )
    doc_id = "qr_off_" + hashlib.sha256(
        f"{uid}:{req.attemptId}".encode()
    ).hexdigest()[:40]
    ref = client.collection("quizResults").document(doc_id)

    def work(transaction):
        doc = txn_get(transaction, ref)
        if doc.exists:
            stored = doc.to_dict() or {}
            if stored.get("userId") != uid:
                raise HTTPException(
                    status_code=409,
                    detail="This attempt id was already used.",
                )
            return {
                "alreadyRecorded": True,
                "total": stored.get("totalQuestions", total),
                "correct": stored.get("correctAnswers", correct),
                "accuracy": stored.get("accuracy", summary["accuracy"]),
                "source": "offline",
            }
        now_epoch = int(time.time())
        now = datetime.fromtimestamp(now_epoch, timezone.utc)
        transaction.set(ref, {
            "userId": uid,
            "quizTitle": f"Offline Quiz - {subject}",
            "totalQuestions": total,
            "correctAnswers": correct,
            "accuracy": summary["accuracy"],
            "timeSpent": req.timeSpentSeconds,
            "completedAt": now,
            "completedAtEpoch": now_epoch,
            "startedAt": now,
            "subject": subject,
            "difficulty": "offline",
            "source": "offline",
            # Aggregate doc-size budget (DB-08), same ladder.
            "questions": _fit_rows_to_budget(
                rows, SESSION_DOC_BUDGET_BYTES
            ),
        })
        return summary

    try:
        return _run_quiz_transaction(client, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("offline result failed")
        raise HTTPException(
            status_code=503,
            detail="Could not save the offline result. "
                   "Please try again later.",
        ) from None


def _lookup_question_details(client, question_id: str):
    """Bank/pool details for a bookmark snapshot, or None.

    Built-in bank first (no read), then the pool including
    quarantined rows the user just generated (bookmarking your own
    question is not serving it to others). Unknown ids return None
    and the bookmark is stored minimal -- the toggle must not fail
    just because details cannot be resolved.
    """
    try:
        # O(1) served-bank index instead of a whole-bank scan.
        entry = mock_bank.served_entry(question_id)
        if entry is not None:
            return _bank_serving_row(entry)
    except Exception:
        logger.exception("Built-in bank unavailable for bookmark")
    try:
        q_doc = client.collection("questions").document(question_id).get()
    except Exception:
        logger.exception("Failed to load question for bookmark")
        return None
    if not q_doc.exists:
        return None
    return _valid_bank_question(
        q_doc.to_dict() or {}, allow_quarantined=True
    )


def _check_bookmark_budget(current: dict, question_id: str,
                           value: dict) -> None:
    """Aggregate doc-size guard for userBookmarks (DB-08).

    500 detail objects can exceed the 1 MiB doc limit long before
    the key cap; reject the new bookmark honestly instead of
    letting the write fail (or silently truncating someone else's
    stored bookmark).
    """
    active = _normalize_bookmarks(current)
    if question_id not in active and len(active) >= BOOKMARK_LIMIT:
        raise HTTPException(
            status_code=400,
            detail=(
                "Bookmark limit reached (500). Remove some "
                "bookmarks first."
            ),
        )
    merged = dict(current)
    merged[question_id] = value
    if _estimate_doc_bytes(merged) > MAX_DOC_BYTES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Bookmark storage is full. Remove some bookmarks "
                "first."
            ),
        )


@router.post("/record-progress")
def record_progress(req: ProgressRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Bookmark a question, or record one server-verified attempt.

    Runtime F-1 hardening -- the old endpoint incremented
    userProgress from the client's isCorrect claim, so progress was
    farmable and double-counted with the client-side save:

    - No ``selectedIndex``: bookmark-only. Updates
      ``userBookmarks/{uid}`` and records NO attempt (bookmark
      toggles used to add a phantom attempt each time).
    - With ``selectedIndex``: the question is loaded from the
      server bank (``questions/{questionId}``), validated, and
      correctness is derived server-side; client isCorrect/subject/
      topic are ignored. Unknown/malformed question -> 400, nothing
      recorded. One attempt per (user, question) ever via a
      progressRecords marker in the same transaction -- repeats
      return alreadyRecorded=true and do not inflate counters.
      (Quiz attempts count through quiz-submit, once per session.)

    The uid always comes from the verified token.
    """
    uid = current_user["uid"]
    client = _get_db()
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="Progress storage is temporarily unavailable. "
                   "Please try again later.",
        )
    topic = req.topic.strip() or "Unknown"
    if topic in (".", "..") or (
        topic.startswith("__") and topic.endswith("__")
    ):
        # Reserved/invalid Firestore document-id shapes.
        raise HTTPException(status_code=400, detail="Invalid topic.")

    if req.selectedIndex is None:
        # Bookmark-only path: no progress counters move. Bounded
        # (M9): strict id shape (model) + a hard cap on ACTIVE
        # bookmarks (legacy false entries do not count, DB-01)
        # + an aggregate doc-size budget (DB-08). New writes use
        # the one canonical details-object shape; removal deletes
        # the key (never writes false).
        try:
            bookmarks_ref = client.collection("userBookmarks").document(uid)
            if req.isBookmarked:
                existing = bookmarks_ref.get()
                current = (existing.to_dict() or {}) if existing.exists else {}
                active = _normalize_bookmarks(current)
                if (
                    req.questionId not in active
                    and len(active) >= BOOKMARK_LIMIT
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="Bookmark limit reached (500). Remove some bookmarks first.",
                    )
                value = _bookmark_value(
                    req.questionId,
                    _lookup_question_details(client, req.questionId),
                )
                _check_bookmark_budget(current, req.questionId, value)
                bookmarks_ref.set(
                    {req.questionId: value}, merge=True
                )
            else:
                bookmarks_ref.set(
                    {req.questionId: firestore.DELETE_FIELD},
                    merge=True,
                )
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to update bookmark for user %s", uid)
            raise HTTPException(
                status_code=503,
                detail="Could not update bookmark. Please try again later.",
            ) from None
        return {
            "status": "success",
            "message": "Bookmark updated",
            "data": {
                "questionId": req.questionId,
                "isBookmarked": req.isBookmarked,
                "progressRecorded": False,
                "alreadyRecorded": False,
            },
        }

    # Verified-attempt path. Built-in bank ids verify against the
    # server bank (features sweep: they used to 400); pool ids
    # verify against the pool, including quarantined rows the user
    # just generated (allow_quarantined -- verification is not
    # serving to others).
    question = None
    try:
        entry = mock_bank.served_entry(req.questionId)
        if entry is not None:
            question = _bank_serving_row(entry)
    except Exception:
        logger.exception("Built-in bank unavailable for record-progress")
    if question is None:
        try:
            q_doc = client.collection("questions").document(req.questionId).get()
        except Exception:
            logger.exception("Failed to load question for record-progress")
            raise HTTPException(
                status_code=503,
                detail="Progress storage is temporarily unavailable. "
                       "Please try again later.",
            ) from None
        question = (
            _valid_bank_question(
                q_doc.to_dict() or {}, allow_quarantined=True
            )
            if q_doc.exists else None
        )
    if question is None:
        raise HTTPException(
            status_code=400,
            detail=(
                "This question cannot be verified server-side, so no "
                "progress was recorded. Submit the quiz to record "
                "progress."
            ),
        )
    if not (0 <= req.selectedIndex < len(question["options"])):
        raise HTTPException(
            status_code=400,
            detail="Selected option index is out of range.",
        )
    is_correct = req.selectedIndex == question["answer_index"]
    subject = question["subject"]
    topic = question["topic"]
    marker_ref = client.collection("progressRecords").document(
        f"{uid}_{req.questionId}"
    )

    bookmarks_ref = client.collection("userBookmarks").document(uid)

    def work(transaction):
        marker = txn_get(transaction, marker_ref)
        # Read bookmarks before any write (transaction rule) when
        # this call also bookmarks: cap + doc-size budget checks
        # need the current doc (DB-01/DB-08).
        current_bookmarks = {}
        if req.isBookmarked:
            bookmarks_doc = txn_get(transaction, bookmarks_ref)
            current_bookmarks = (
                (bookmarks_doc.to_dict() or {})
                if bookmarks_doc.exists else {}
            )
        if marker.exists:
            # Retention (M9/M10): a marker older than 90 days no
            # longer blocks relearning the same question.
            recorded = (marker.to_dict() or {}).get("recordedAtEpoch")
            try:
                recorded = int(recorded)
            except (TypeError, ValueError):
                recorded = 0
            if int(time.time()) - recorded < 90 * 24 * 3600:
                if req.isBookmarked:
                    # Already-recorded attempt: the bookmark toggle
                    # still applies (canonical object shape).
                    value = _bookmark_value(req.questionId, question)
                    _check_bookmark_budget(
                        current_bookmarks, req.questionId, value
                    )
                    transaction.set(
                        bookmarks_ref,
                        {req.questionId: value},
                        merge=True,
                    )
                return True  # already recorded; counters untouched
        _apply_progress(
            transaction, client, uid,
            {(subject, topic): [1, 1 if is_correct else 0]},
        )
        marker_expires = datetime.fromtimestamp(
            int(time.time()) + 90 * 24 * 3600, timezone.utc
        )
        transaction.set(marker_ref, {
            "uid": uid,
            "questionId": req.questionId,
            "isCorrect": is_correct,
            "recordedAtEpoch": int(time.time()),
            # Genuine 90-day retention: TTL on cleanupExpiresAt only.
            "cleanupExpiresAt": marker_expires,
        })
        if req.isBookmarked:
            value = _bookmark_value(req.questionId, question)
            _check_bookmark_budget(
                current_bookmarks, req.questionId, value
            )
            transaction.set(
                bookmarks_ref,
                {req.questionId: value},
                merge=True,
            )
        return False

    try:
        already = _run_quiz_transaction(client, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to record progress for user %s", uid)
        raise HTTPException(
            status_code=503,
            detail="Could not record progress. Please try again later.",
        ) from None
    return {
        "status": "success",
        "message": "Progress already recorded" if already else "Progress recorded",
        "data": {
            "questionId": req.questionId,
            "isCorrect": is_correct,
            "isBookmarked": req.isBookmarked,
            "subject": subject,
            "topic": topic,
            "progressRecorded": not already,
            "alreadyRecorded": already,
        },
    }


@router.post("/chat")
def ai_chat(payload: ChatRequest, current_user: dict = Depends(enforce_write_rate_limit)):
    """Closed: AI is only for JARVIS (mentor) and photo scanning.

    The separate AI doubt chat is retired; students use the JARVIS
    voice mentor instead. Honest 410, never a fake reply.
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "AI doubt chat is closed. Use the JARVIS mentor for "
            "doubts, or photo scanning for handwritten solutions."
        ),
    )
