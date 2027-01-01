"""Minimal admin backend (operator panel API).

The frontend admin panel (/admin) drives this surface. Every route sits behind the usual
router-level auth in main.py, a per-handler rate limit, and the
shared admin gate (``app.core.auth.require_admin``: ``admin`` custom
claim ``is True`` or uid in ``ADMIN_ALLOWED_UIDS`` /
``METRICS_ALLOWED_UIDS``). A signed-in student gets 403, no token
gets 401 -- the same gate ``GET /api/v1/metrics`` uses.

Routes:
  GET  /api/v1/admin/overview
       Real Firestore counts for the collections that actually exist
       (users, questions + pending_review queue, quizResults,
       battles, mockAttempts, assessmentAttempts, notifications).
       A count that cannot be read is omitted and named in
       ``unavailable`` -- never replaced with a made-up number.
  GET  /api/v1/admin/questions/review?limit=
       The quarantined AI question pool (``questions`` docs with
       ``reviewStatus == "pending_review"`` from the import
       endpoint below), answer key included --
       the reviewer cannot judge a question without it, and this
       surface is admin-only.
  POST /api/v1/admin/questions/{question_id}/approve | /reject
       Flip ``reviewStatus`` to ``approved`` / ``rejected`` and stamp
       the audit fields ``reviewedBy`` (admin uid), ``reviewedAt``
       (server timestamp) and ``reviewedAtEpoch``. Reject accepts an
       optional JSON body ``{"reason": "..."}`` (<=500 chars) saved
       server-side as ``reviewReason`` with the same audit stamp
       (M-14); approve clears any earlier reason. Approved rows are
       then served by the pool reader; rejected rows stay quarantined.
  POST /api/v1/admin/questions/{question_id}/undo
       Undo an approve/reject: ``reviewStatus`` back to
       ``pending_review``, reason cleared, undo audit stamped
       (``reviewUndoneBy``/``reviewUndoneAt``/``reviewUndoneAtEpoch``
       + ``lastReviewAction``). Idempotent on an already-pending row.
  POST /api/v1/admin/questions/import
       Daily question intake (up to 100 per call): validated,
       deduped by content hash, stored quarantined as
       pending_review -- never served until approved above.
  GET  /api/v1/admin/users?limit=&offset=
       Bounded user list projected to non-sensitive fields only
       (uid, displayName, email if the doc has one, jeeCoins,
       streak, created). No memory, unlocks, preferences or tokens.
"""

import logging
import re
from typing import Annotated
import time
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from firebase_admin import firestore

from app.core.answer_format import explanation_format_problem
from app.core.auth import require_admin
from app.core.firestore_txn import txn_get
from app.core.rate_limit import (
    enforce_read_rate_limit,
    enforce_write_rate_limit,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_QUESTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_REVIEW_LIMIT = 100
MAX_USERS_LIMIT = 100
# Offset paging is a minimal-panel convenience, not a data export:
# cap how deep a single call can scan.
MAX_USERS_OFFSET = 5000

# (response key, collection, optional equality filter). Only
# collections the code actually writes -- see the module docstring.
_OVERVIEW_COUNTS = (
    ("users", "users", None),
    ("questions", "questions", None),
    ("questionsPendingReview", "questions",
     ("reviewStatus", "pending_review")),
    ("quizResults", "quizResults", None),
    ("battles", "battles", None),
    ("mockAttempts", "mockAttempts", None),
    ("assessmentAttempts", "assessmentAttempts", None),
    ("notifications", "notifications", None),
    # DB-20: session accumulation must be visible to the operator.
    ("quizSessions", "quizSessions", None),
)


def _count(query) -> int:
    """Count a collection/query without downloading every document.

    Uses Firestore's count aggregation when available; falls back to
    streaming (the in-memory fake in tests has no aggregation).
    """
    count_method = getattr(query, "count", None)
    if callable(count_method):
        result = count_method().get()
        # Real SDK: [[AggregationResult(value=...)]]; be lenient about
        # the exact wrapper shape but never invent a number.
        first = result[0]
        if isinstance(first, (list, tuple)):
            first = first[0]
        value = getattr(first, "value", first)
        return int(value)
    return sum(1 for _ in query.stream())


def _bounded_text(value, maximum: int):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:maximum] if value else None


def _bounded_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _serialisable_time(value):
    """Firestore timestamp / epoch / string -> JSON-safe, else None."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return None


def _public_review_question(question_id: str, data: dict) -> dict:
    options = data.get("options")
    return {
        "id": question_id,
        "subject": _bounded_text(data.get("subject"), 50),
        "topic": _bounded_text(data.get("topic"), 100),
        "difficulty": _bounded_text(data.get("difficulty"), 50),
        "question": _bounded_text(data.get("question"), 5000),
        "options": (
            [o[:1000] if isinstance(o, str) else o for o in options[:8]]
            if isinstance(options, list) else []
        ),
        # Admin-only surface: the reviewer needs the key.
        "answer_index": _bounded_int(data.get("answer_index")),
        "correctAnswer": _bounded_text(data.get("correctAnswer"), 1000),
        "hint": _bounded_text(data.get("hint"), 2000),
        "explanation": _bounded_text(data.get("explanation"), 10000),
        "source": _bounded_text(data.get("source"), 50),
        "reviewStatus": _bounded_text(data.get("reviewStatus"), 50),
        "generatedAtEpoch": _bounded_int(data.get("generatedAtEpoch")),
        "createdAt": _serialisable_time(data.get("createdAt")),
    }


def _public_admin_user(uid: str, data: dict) -> dict:
    created = _serialisable_time(data.get("createdAt"))
    if created is None:
        created = _serialisable_time(data.get("createdAtEpoch"))
    return {
        "uid": uid,
        "displayName": (
            _bounded_text(data.get("displayName"), 100)
            or _bounded_text(data.get("name"), 100)
        ),
        # Only if the user doc actually carries one (signup writes
        # it); never synthesised from anything else.
        "email": _bounded_text(data.get("email"), 254),
        "jeeCoins": _bounded_int(data.get("jeeCoins")),
        "streak": _bounded_int(data.get("streak")),
        "createdAt": created,
    }


@router.get("/overview")
def admin_overview(
    current_user: dict = Depends(enforce_read_rate_limit),
):
    require_admin(current_user)
    try:
        db = firestore.client()
    except Exception:
        logger.exception("admin overview: Firestore unavailable")
        raise HTTPException(
            status_code=503,
            detail="Admin data is unavailable right now. Please try again later.",
        ) from None
    counts = {}
    unavailable = []
    for key, collection, equality in _OVERVIEW_COUNTS:
        try:
            query = db.collection(collection)
            if equality is not None:
                query = query.where(equality[0], "==", equality[1])
            counts[key] = _count(query)
        except Exception:
            # Honest omission: no fabricated zero for a failed read.
            logger.exception("admin overview: count failed for %s", key)
            unavailable.append(key)
    return {
        "success": True,
        "counts": counts,
        "unavailable": unavailable,
        "generatedAtEpoch": int(time.time()),
    }


@router.get("/questions/review")
def admin_questions_review(
    limit: int = Query(default=50, ge=1, le=MAX_REVIEW_LIMIT),
    cursor: str | None = Query(default=None, max_length=128),
    current_user: dict = Depends(enforce_read_rate_limit),
):
    require_admin(current_user)
    try:
        db = firestore.client()
        # Doc-id order (DB-07): stable pages instead of an
        # arbitrary window; generatedAtEpoch order would drop
        # legacy pending rows missing that field. Projection:
        # only reviewer fields (DB-06).
        query = (
            db.collection("questions")
            .where("reviewStatus", "==", "pending_review")
            .order_by("__name__")
        )
        if cursor:
            if not _QUESTION_ID_RE.match(cursor):
                raise HTTPException(
                    status_code=400, detail="Invalid cursor.")
            # Cursor by document reference (the __name__ order
            # value): no extra document read just to page.
            query = query.start_after(
                [db.collection("questions").document(cursor)])
        docs = (
            query
            .select([
                "subject", "topic", "difficulty", "question",
                "options", "answer_index", "correctAnswer", "hint",
                "explanation", "source", "reviewStatus",
                "generatedAtEpoch", "createdAt",
            ])
            .limit(limit)
            .stream()
        )
        questions = [
            _public_review_question(doc.id, doc.to_dict() or {})
            for doc in docs
        ]
    except HTTPException:
        raise
    except Exception:
        logger.exception("admin review queue read failed")
        raise HTTPException(
            status_code=503,
            detail="Review queue is unavailable right now. Please try again later.",
        ) from None
    return {
        "success": True,
        "questions": questions,
        "count": len(questions),
        "limit": limit,
        "nextCursor": (
            questions[-1]["id"] if len(questions) == limit else None
        ),
    }


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Optional: old clients POST with no body at all. Bounded and
    # stripped; an empty/whitespace reason is stored as no reason.
    reason: str | None = Field(default=None, max_length=500)


def _clean_reason(reason):
    if not isinstance(reason, str):
        return None
    reason = reason.strip()
    return reason[:500] if reason else None


def _approval_problem(data: dict):
    """None if the row may serve, else why approval is refused.

    No question reaches students without a verified answer key and
    solution: subject/topic on the JEE Main 2026 syllabus, 4
    distinct options, answer_index in range (or legacy correctAnswer
    matching one option), non-empty explanation.
    """
    from app.services import mock_bank

    subject = data.get("subject")
    if subject not in mock_bank.SYLLABUS_UNITS:
        return "subject is not Physics/Chemistry/Maths"
    if data.get("topic") not in mock_bank.SYLLABUS_UNITS[subject]:
        return "topic is not a JEE Main 2026 syllabus unit for this subject"
    question = data.get("question")
    if not isinstance(question, str) or not question.strip():
        return "question text is empty"
    options = data.get("options")
    if (
        not isinstance(options, list) or len(options) != 4
        or any(not isinstance(o, str) or not o.strip() for o in options)
        or len({o.strip() for o in options}) != 4
    ):
        return "options must be 4 distinct non-empty texts"
    answer_index = data.get("answer_index")
    if isinstance(answer_index, bool) or not isinstance(answer_index, int)             or not (0 <= answer_index < 4):
        legacy = data.get("correctAnswer")
        if legacy not in options:
            return "no valid answer key (answer_index / correctAnswer)"
    return explanation_format_problem(data.get("explanation"))

def _review_question(question_id: str, decision: str, current_user: dict,
                     reason=None):
    """Approve/reject/undo one pooled question, transactionally.

    ``decision`` is "approved", "rejected" or "pending_review"
    (undo). Every transition stamps who/when; reject also saves the
    (optional) reason, approve/undo clear it, so the stored row
    always explains its current state and nothing stale survives.
    """
    require_admin(current_user)
    if not _QUESTION_ID_RE.match(question_id or ""):
        raise HTTPException(status_code=404, detail="Question not found.")
    reviewed_at_epoch = int(time.time())
    clean_reason = _clean_reason(reason) if decision == "rejected" else None
    try:
        db = firestore.client()
        ref = db.collection("questions").document(question_id)

        @firestore.transactional
        def work(transaction):
            # Transactional read-check-set (DB-17): two admins
            # deciding at once cannot leave status and audit
            # fields from different decisions.
            doc = txn_get(transaction, ref)
            if not doc.exists:
                raise HTTPException(
                    status_code=404, detail="Question not found."
                )
            data = doc.to_dict() or {}
            previous = data.get("reviewStatus")
            if decision == "approved" and previous != "approved":
                # Gate the transition into serving; re-approving an
                # already-approved legacy row stays idempotent.
                problem = _approval_problem(data)
                if problem:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Cannot approve: {problem}.",
                    )
            if previous == decision and not (
                # Re-rejecting with a new reason updates the audit
                # reason instead of silently keeping the old one.
                decision == "rejected" and clean_reason
                and clean_reason != data.get("reviewReason")
            ):
                return previous, True, data
            update = {
                "reviewStatus": decision,
                "reviewedBy": current_user["uid"],
                "reviewedAt": firestore.SERVER_TIMESTAMP,
                "reviewedAtEpoch": reviewed_at_epoch,
                "lastReviewAction": (
                    "undo" if decision == "pending_review" else decision
                ),
                # Reason belongs to a rejection only.
                "reviewReason": (
                    clean_reason if clean_reason
                    else firestore.DELETE_FIELD
                ),
            }
            if decision == "pending_review":
                update.update({
                    "reviewUndoneBy": current_user["uid"],
                    "reviewUndoneAt": firestore.SERVER_TIMESTAMP,
                    "reviewUndoneAtEpoch": reviewed_at_epoch,
                })
            transaction.set(ref, update, merge=True)
            return previous, False, data

        previous, already, data = work(db.transaction())
        if already:
            return {
                "success": True,
                "id": question_id,
                "reviewStatus": decision,
                "previousReviewStatus": previous,
                "alreadyInStatus": True,
                "reviewedBy": data.get("reviewedBy"),
                "reviewedAtEpoch": _bounded_int(
                    data.get("reviewedAtEpoch")
                ),
                "reviewReason": _bounded_text(
                    data.get("reviewReason"), 500
                ),
            }
    except HTTPException:
        raise
    except Exception:
        logger.exception("admin question review write failed")
        raise HTTPException(
            status_code=503,
            detail="Could not save the review right now. Please try again later.",
        ) from None
    logger.info(
        "admin %s question %s -> %s",
        current_user["uid"], question_id, decision,
    )
    return {
        "success": True,
        "id": question_id,
        "reviewStatus": decision,
        "previousReviewStatus": previous,
        "alreadyInStatus": False,
        "reviewedBy": current_user["uid"],
        "reviewedAtEpoch": reviewed_at_epoch,
        "reviewReason": clean_reason,
    }


@router.post("/questions/{question_id}/approve")
def admin_approve_question(
    question_id: str,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    return _review_question(question_id, "approved", current_user)


@router.post("/questions/{question_id}/reject")
def admin_reject_question(
    question_id: str,
    payload: RejectRequest | None = Body(default=None),
    current_user: dict = Depends(enforce_write_rate_limit),
):
    return _review_question(
        question_id, "rejected", current_user,
        reason=payload.reason if payload else None,
    )


@router.post("/questions/{question_id}/undo")
def admin_undo_question_review(
    question_id: str,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    return _review_question(
        question_id, "pending_review", current_user
    )


class BulkReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Roz ke 100 sawal ek call mein approve/reject ho sakte hain.
    questionIds: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        ..., min_length=1, max_length=100
    )
    decision: str = Field(..., pattern=r"^(approved|rejected|pending_review)$")
    reason: str | None = Field(default=None, max_length=500)


@router.post("/questions/bulk-review")
def admin_bulk_review(
    payload: BulkReviewRequest,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Bulk approve/reject/undo (daily 100), per-id honest results.

    Each id goes through the same transactional validation/audit
    path as the single review endpoints; one bad id never blocks
    or silently passes the rest.
    """
    require_admin(current_user)
    results = []
    for question_id in payload.questionIds:
        try:
            outcome = _review_question(
                question_id, payload.decision, current_user,
                reason=payload.reason,
            )
            results.append({
                "id": question_id, "success": True,
                "reviewStatus": outcome["reviewStatus"],
                "alreadyInStatus": outcome["alreadyInStatus"],
            })
        except HTTPException as exc:
            results.append({
                "id": question_id, "success": False,
                "statusCode": exc.status_code, "detail": exc.detail,
            })
    return {
        "success": True,
        "decision": payload.decision,
        "reviewed": sum(1 for r in results if r["success"]),
        "failed": sum(1 for r in results if not r["success"]),
        "results": results,
    }

class ImportQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(..., pattern=r"^(Physics|Chemistry|Maths)$")
    topic: str = Field(..., min_length=1, max_length=100)
    question: str = Field(..., min_length=1, max_length=5000)
    options: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        ..., min_length=4, max_length=4
    )
    # Exactly one key form: answer_index, or correctAnswer text
    # matching one option. Stored canonically as answer_index only.
    answer_index: StrictInt | None = Field(default=None, ge=0, le=3)
    correctAnswer: str | None = Field(default=None, max_length=1000)
    hint: str | None = Field(default=None, max_length=2000)
    explanation: str | None = Field(default=None, max_length=10000)
    difficulty: str | None = Field(default=None, max_length=50)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Roz 100 sawal: one call carries a full day's intake.
    questions: list[ImportQuestion] = Field(
        ..., min_length=1, max_length=100
    )
    source: str = Field(
        default="admin_import", min_length=1, max_length=50,
        pattern=r"^[A-Za-z0-9_-]+$",
    )


@router.post("/questions/import")
def admin_import_questions(
    payload: ImportRequest,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Daily intake: validate + dedupe + quarantine for review.

    Imported rows are NEVER served directly: they land as
    reviewStatus="pending_review" and only the approve action
    above puts them in front of students. Duplicates (same
    subject + normalised question text, in this batch or already
    pooled) are skipped, not duplicated. Invalid rows are named
    by index with a reason; valid rows still import.
    """
    require_admin(current_user)
    from app.api.v1.endpoints.questions import (
        _content_hash,
        _generated_id,
        enrich_and_save_questions,
    )
    from app.services import mock_bank

    valid = []
    invalid = []
    seen_hashes = set()
    duplicates = 0
    for index, item in enumerate(payload.questions):
        topic = item.topic.strip()
        if topic not in mock_bank.SYLLABUS_UNITS[item.subject]:
            invalid.append({
                "index": index,
                "reason": "topic is not a JEE Main 2026 syllabus unit for this subject",
            })
            continue
        options = [o.strip() for o in item.options]
        if any(not o or len(o) > 1000 for o in options) or \
                len({o.strip() for o in options}) != 4:
            invalid.append({
                "index": index,
                "reason": "options must be 4 distinct non-empty texts",
            })
            continue
        if (item.answer_index is None) == (item.correctAnswer is None):
            invalid.append({
                "index": index,
                "reason": "give exactly one of answer_index or correctAnswer",
            })
            continue
        if item.correctAnswer is not None:
            answer = item.correctAnswer.strip()
            if answer not in options:
                invalid.append({
                    "index": index,
                    "reason": "correctAnswer is not one of the options",
                })
                continue
            answer_index = options.index(answer)
        else:
            answer_index = item.answer_index
        if not (item.explanation or "").strip():
            invalid.append({
                "index": index,
                "reason": "explanation (solution) is required -- no question enters the database without answer + solution",
            })
            continue
        format_problem = explanation_format_problem(item.explanation)
        if format_problem:
            invalid.append({"index": index, "reason": format_problem})
            continue
        question = item.question.strip()
        content_hash = _content_hash(item.subject, question)
        if content_hash in seen_hashes:
            duplicates += 1
            continue
        seen_hashes.add(content_hash)
        valid.append({
            "id": _generated_id(item.subject, question),
            "subject": item.subject,
            "topic": topic,
            "question": question,
            "options": options,
            "answer_index": answer_index,
            "hint": (item.hint or "").strip() or None,
            "explanation": (item.explanation or "").strip() or None,
            "difficulty": (item.difficulty or "").strip() or "Medium",
        })
    saved = 0
    if valid:
        try:
            saved = enrich_and_save_questions(
                valid, source=payload.source
            ) or 0
        except Exception:
            logger.exception("admin question import failed")
            raise HTTPException(
                status_code=503,
                detail="Question import is unavailable right now. Please try again later.",
            ) from None
    duplicates += len(valid) - saved
    return {
        "success": True,
        "received": len(payload.questions),
        "imported": saved,
        "duplicates": duplicates,
        "invalid": invalid,
        "reviewStatus": "pending_review",
    }


@router.get("/users")
def admin_users(
    limit: int = Query(default=50, ge=1, le=MAX_USERS_LIMIT),
    offset: int = Query(default=0, ge=0, le=MAX_USERS_OFFSET),
    current_user: dict = Depends(enforce_read_rate_limit),
):
    require_admin(current_user)
    try:
        db = firestore.client()
        # Doc-id order + offset pagination (DB-07): user docs
        # have no guaranteed sort field (createdAt is not written
        # by every path, and order_by on it would silently drop
        # docs), but __name__ always exists, so pages are stable
        # instead of duplicating/skipping rows as users are added.
        # Projection: only the projected admin fields (DB-06) --
        # ai_memory/preferences/history never leave Firestore.
        # One extra row answers hasMore honestly; offset is capped
        # (MAX_USERS_OFFSET) because Firestore bills skipped docs.
        docs = list(
            db.collection("users")
            .order_by("__name__")
            .select([
                "displayName", "name", "email", "jeeCoins",
                "streak", "createdAt", "createdAtEpoch",
            ])
            .offset(offset)
            .limit(limit + 1)
            .stream()
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("admin users read failed")
        raise HTTPException(
            status_code=503,
            detail="User list is unavailable right now. Please try again later.",
        ) from None
    page = docs[:limit]
    return {
        "success": True,
        "users": [
            _public_admin_user(doc.id, doc.to_dict() or {})
            for doc in page
        ],
        "count": len(page),
        "limit": limit,
        "offset": offset,
        "hasMore": len(docs) > limit,
    }
