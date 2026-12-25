"""Minimal admin backend (operator panel API).

There is no admin UI in the frontend yet; this is the server surface
an admin panel (or curl) drives. Every route sits behind the usual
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
       ``reviewStatus == "pending_review"``; see
       questions.enrich_and_save_questions), answer key included --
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
  GET  /api/v1/admin/users?limit=&offset=
       Bounded user list projected to non-sensitive fields only
       (uid, displayName, email if the doc has one, jeeCoins,
       streak, created). No memory, unlocks, preferences or tokens.
"""

import logging
import re
import time
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from firebase_admin import firestore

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
    current_user: dict = Depends(enforce_read_rate_limit),
):
    require_admin(current_user)
    try:
        db = firestore.client()
        # Doc-id order (DB-07): stable pages instead of an
        # arbitrary window; generatedAtEpoch order would drop
        # legacy pending rows missing that field. Projection:
        # only reviewer fields (DB-06).
        docs = (
            db.collection("questions")
            .where("reviewStatus", "==", "pending_review")
            .order_by("__name__")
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
