"""Diagnostic assessment: server-scored, no coins (P3).

Replaces the old client-side assessment page that showed every user
the same fabricated score/rank. This is a *diagnostic*: it measures
subject-wise strengths from a balanced 30-question sample
(10 per subject) of the 362-question JEE Main 2026 bank and
awards **no coins** -- paying
for a diagnostic would incentivise gaming the measurement, and the
mock test already owns the coin economy.

Contract (frontend assessment page builds on exactly this):

    POST /api/v1/users/assessment/start      (auth, body optional)
      body: { "uid": "<optional, must match token>" }
      200: { success, diagnostic: true, coinsAwarded: 0, attemptId,
             total, maxScore, marksCorrect: 4, marksIncorrect: -1,
             durationSeconds, startedAtEpoch, expiresAtEpoch,
             subjects: [ { subject, total } ],
             questions: [ { id, subject, topic, question,
                            options[4] } ] }
           // answer key / hint / explanation are NEVER in start.
           // question + option order shuffled per attempt.
           // Idempotent-ish: if the user already has an unexpired
           // in-progress attempt, that same attempt is returned
           // (resumed: true) instead of minting a new document.

    POST /api/v1/users/assessment/submit     (auth)
      body: { uid?, attemptId,
              answers: [ { questionId, selectedIndex } ] }
            // selectedIndex indexes start's options[]; null or an
            // omitted question = unattempted. Client-sent score /
            // correct / coins fields are rejected (extra="forbid"
            // request model -> 422), never trusted.
      200: { success, diagnostic: true, coinsAwarded: 0, attemptId,
             alreadySubmitted, total, correct, incorrect,
             unattempted, score, maxScore, accuracy,
             subjectBreakdown: [ { subject, total, correct,
               incorrect, unattempted, score, maxScore,
               accuracy } ],
             weakTopics: [ { subject, topic, incorrect,
                             unattempted } ],
             results: [ { questionId, subject, topic,
               selectedIndex, correctIndex, correctAnswer,
               isCorrect, hint, explanation } ],
             submittedAtEpoch }
           // score = +4*correct -1*incorrect (JEE pattern).
           // accuracy = correct/total*100, 1 decimal, null if
           // total is 0. Repeat submit returns the stored result
           // with alreadySubmitted: true and writes nothing again.
      400 unknown/duplicate question or index out of range
      404 attempt missing OR owned by someone else (identical)
      410 attempt expired (duration + 15 min grace)

    GET /api/v1/users/assessment/history     (auth)
      200: { success, lastAssessment: <summary|null>,
             assessmentHistory: [ <summary>, ... ] }  // newest first
           summary = { attemptId, submittedAtEpoch, total, correct,
             incorrect, unattempted, score, maxScore, accuracy,
             subjectBreakdown }

Storage: attempts in ``assessmentAttempts/{attemptId}`` (server-only
collection; firestore.rules default-denies it for clients) are the
single source of truth. History is derived from submitted attempts
(newest first, capped 20); legacy ``users/{uid}.lastAssessment`` /
``assessmentHistory`` copies are read only as a fallback for
pre-derivation rows and are no longer written.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from firebase_admin import firestore
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.core.auth import require_same_uid
from app.core.rate_limit import enforce_read_rate_limit, enforce_write_rate_limit
from app.services.mock_bank import (
    bank_by_id, load_bank, pick_balanced, public_question,
)
from app.core.firestore_txn import txn_get

logger = logging.getLogger(__name__)

router = APIRouter()

ASSESSMENT_DURATION_SECONDS = 45 * 60
ASSESSMENT_QUESTIONS_PER_SUBJECT = 10
ASSESSMENT_SUBMIT_GRACE_SECONDS = 15 * 60
MARKS_CORRECT = 4
MARKS_INCORRECT = -1
HISTORY_LIMIT = 20
SUBJECT_ORDER = ("Physics", "Chemistry", "Maths")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AssessmentStart(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)


class AssessmentAnswer(_StrictModel):
    questionId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    selectedIndex: Optional[StrictInt] = Field(default=None, ge=0, le=10)


class AssessmentSubmit(_StrictModel):
    uid: Optional[str] = Field(default=None, max_length=128)
    attemptId: str = Field(
        ..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"
    )
    answers: List[AssessmentAnswer] = Field(
        default_factory=list, max_length=100
    )


def _run_transaction(db, work):
    @firestore.transactional
    def _wrapped(transaction):
        return work(transaction)

    return _wrapped(db.transaction())


def _accuracy(correct: int, total: int):
    return round(correct / total * 100, 1) if total > 0 else None


def _start_response(attempt_id: str, attempt: dict, bank: dict,
                    resumed: bool) -> dict:
    questions = []
    subjects: dict[str, int] = {}
    for qid in attempt.get("questionIds") or []:
        question = bank.get(qid)
        if question is None:
            continue
        order = (attempt.get("optionOrders") or {}).get(qid) or list(
            range(len(question["options"]))
        )
        questions.append(
            public_question(
                question, [question["options"][i] for i in order]
            )
        )
        subjects[question["subject"]] = subjects.get(question["subject"], 0) + 1
    return {
        "success": True,
        "diagnostic": True,
        "coinsAwarded": 0,
        "attemptId": attempt_id,
        "resumed": resumed,
        "total": len(questions),
        "maxScore": len(questions) * MARKS_CORRECT,
        "marksCorrect": MARKS_CORRECT,
        "marksIncorrect": MARKS_INCORRECT,
        "durationSeconds": ASSESSMENT_DURATION_SECONDS,
        "startedAtEpoch": attempt.get("createdAtEpoch"),
        "expiresAtEpoch": attempt.get("expiresAtEpoch"),
        "subjects": [
            {"subject": s, "total": subjects[s]}
            for s in SUBJECT_ORDER
            if s in subjects
        ] + [
            {"subject": s, "total": n}
            for s, n in subjects.items()
            if s not in SUBJECT_ORDER
        ],
        "questions": questions,
    }


@router.post("/assessment/start")
def assessment_start(
    request: Optional[AssessmentStart] = None,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Start (or resume) a diagnostic attempt; questions, no key."""
    uid = require_same_uid(current_user, request.uid if request else None)
    try:
        db = firestore.client()
        bank = bank_by_id()
        now = int(time.time())

        # Resume an unexpired in-progress attempt instead of minting
        # unbounded attempt documents on every page load / retry.
        # The per-user claim pointer is checked first; the bounded
        # query remains as a fallback for pre-claim attempts.
        claim_doc = db.collection("assessmentClaims").document(uid).get()
        if claim_doc.exists:
            claimed_id = (claim_doc.to_dict() or {}).get("attemptId")
            if claimed_id:
                doc = db.collection("assessmentAttempts").document(claimed_id).get()
                attempt = (doc.to_dict() or {}) if doc.exists else {}
                try:
                    exp = int(attempt.get("expiresAtEpoch", 0))
                except (TypeError, ValueError):
                    exp = 0
                if (
                    doc.exists
                    and attempt.get("uid") == uid
                    and attempt.get("status") == "in_progress"
                    and exp > now
                ):
                    return _start_response(doc.id, attempt, bank, resumed=True)
        existing = (
            db.collection("assessmentAttempts")
            .where("uid", "==", uid)
            .where("status", "==", "in_progress")
            .select([
                "uid", "status", "questionIds", "optionOrders",
                "createdAtEpoch", "expiresAtEpoch",
            ])
            .limit(5)
            .stream()
        )
        for doc in existing:
            attempt = doc.to_dict() or {}
            try:
                exp = int(attempt.get("expiresAtEpoch", 0))
            except (TypeError, ValueError):
                continue  # junk epoch: never 500, just not resumable
            if exp > now:
                return _start_response(doc.id, attempt, bank, resumed=True)

        rng = random.SystemRandom()
        questions = pick_balanced(
            load_bank(), ASSESSMENT_QUESTIONS_PER_SUBJECT, rng
        )
        attempt_id = uuid.uuid4().hex
        attempt = {
            "uid": uid,
            "status": "in_progress",
            "questionIds": [q["id"] for q in questions],
            "optionOrders": {},
            "createdAtEpoch": now,
            "expiresAtEpoch": (
                now
                + ASSESSMENT_DURATION_SECONDS
                + ASSESSMENT_SUBMIT_GRACE_SECONDS
            ),
        }
        for question in questions:
            order = list(range(len(question["options"])))
            rng.shuffle(order)
            attempt["optionOrders"][question["id"]] = order
        # Abandoned-doc cleanup only (DB-02): TTL on
        # cleanupExpiresAt only (no expiresAt twin); nulled on submit.
        attempt["cleanupExpiresAt"] = datetime.fromtimestamp(
            attempt["expiresAtEpoch"], timezone.utc
        )
        # Transactional claim (M10): concurrent starts race on the
        # claim doc; the loser returns the winner's attempt instead
        # of minting a second active attempt.
        attempt_ref = db.collection("assessmentAttempts").document(attempt_id)
        claim_ref = db.collection("assessmentClaims").document(uid)

        def claim_work(transaction):
            claim = txn_get(transaction, claim_ref)
            existing_id = (
                (claim.to_dict() or {}).get("attemptId")
                if claim.exists else None
            )
            if existing_id and existing_id != attempt_id:
                doc = txn_get(transaction, 
                    db.collection("assessmentAttempts").document(existing_id)
                )
                existing = (doc.to_dict() or {}) if doc.exists else {}
                try:
                    exp = int(existing.get("expiresAtEpoch", 0))
                except (TypeError, ValueError):
                    exp = 0
                if (
                    doc.exists
                    and existing.get("status") == "in_progress"
                    and exp > now
                ):
                    return existing_id, existing
            transaction.set(attempt_ref, attempt)
            transaction.set(claim_ref, {
                "uid": uid,
                "attemptId": attempt_id,
                "claimedAtEpoch": now,
            })
            return attempt_id, attempt

        final_id, final_attempt = _run_transaction(db, claim_work)
        return _start_response(
            final_id, final_attempt, bank,
            resumed=final_id != attempt_id,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("assessment start failed")
        raise HTTPException(
            status_code=500,
            detail="Could not start the assessment. Please try again later.",
        )


@router.post("/assessment/submit")
def assessment_submit(
    request: AssessmentSubmit,
    current_user: dict = Depends(enforce_write_rate_limit),
):
    """Score an assessment attempt server-side. No coins, ever."""
    uid = require_same_uid(current_user, request.uid)
    answers: dict[str, Optional[int]] = {}
    for answer in request.answers:
        if answer.questionId in answers:
            raise HTTPException(
                status_code=400,
                detail="Duplicate answer for the same question.",
            )
        answers[answer.questionId] = answer.selectedIndex
    try:
        db = firestore.client()
        attempt_ref = db.collection("assessmentAttempts").document(
            request.attemptId
        )
        bank = bank_by_id()

        def work(transaction):
            attempt_doc = txn_get(transaction, attempt_ref)
            attempt = (attempt_doc.to_dict() or {}) if attempt_doc.exists else {}
            if not attempt_doc.exists or attempt.get("uid") != uid:
                raise HTTPException(
                    status_code=404, detail="Assessment attempt not found."
                )
            if attempt.get("status") == "submitted":
                stored = dict(attempt.get("result") or {})
                stored["alreadySubmitted"] = True
                return stored
            try:
                attempt_expires = int(attempt.get("expiresAtEpoch", 0))
            except (TypeError, ValueError):
                attempt_expires = 0
            if int(time.time()) > attempt_expires:
                raise HTTPException(
                    status_code=410,
                    detail=(
                        "This assessment attempt has expired. "
                        "Start a new attempt."
                    ),
                )

            question_ids = attempt.get("questionIds") or []
            option_orders = attempt.get("optionOrders") or {}
            if set(answers) - set(question_ids):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Answers contain questions that are not in "
                        "this attempt."
                    ),
                )

            per_subject: dict[str, dict] = {}
            per_topic: dict[tuple[str, str], dict] = {}
            results = []
            correct = incorrect = unattempted = 0
            for qid in question_ids:
                question = bank.get(qid)
                if question is None:
                    continue
                order = option_orders.get(qid) or list(
                    range(len(question["options"]))
                )
                shuffled = [question["options"][i] for i in order]
                correct_index = shuffled.index(question["correctAnswer"])
                selected = answers.get(qid)
                if selected is not None and not (0 <= selected < len(shuffled)):
                    raise HTTPException(
                        status_code=400,
                        detail="Selected option index is out of range.",
                    )
                if selected is None:
                    outcome = "unattempted"
                    unattempted += 1
                elif shuffled[selected] == question["correctAnswer"]:
                    # Text compare: duplicated correct-option text in
                    # the bank must count either identical pick correct.
                    outcome = "correct"
                    correct += 1
                else:
                    outcome = "incorrect"
                    incorrect += 1

                subj = per_subject.setdefault(
                    question["subject"],
                    {"subject": question["subject"], "total": 0,
                     "correct": 0, "incorrect": 0, "unattempted": 0},
                )
                subj["total"] += 1
                subj[outcome] += 1
                topic_key = (question["subject"], question["topic"])
                topic = per_topic.setdefault(
                    topic_key,
                    {"subject": question["subject"],
                     "topic": question["topic"],
                     "incorrect": 0, "unattempted": 0},
                )
                if outcome in ("incorrect", "unattempted"):
                    topic[outcome] += 1

                results.append({
                    "questionId": qid,
                    "subject": question["subject"],
                    "topic": question["topic"],
                    "selectedIndex": selected,
                    "correctIndex": correct_index,
                    "correctAnswer": question["correctAnswer"],
                    "isCorrect": outcome == "correct",
                    "hint": question.get("hint", ""),
                    "explanation": question.get("explanation", ""),
                })

            total = len(results)
            score = correct * MARKS_CORRECT + incorrect * MARKS_INCORRECT
            breakdown = []
            for subject in SUBJECT_ORDER + tuple(
                s for s in per_subject if s not in SUBJECT_ORDER
            ):
                if subject not in per_subject:
                    continue
                stats = per_subject[subject]
                breakdown.append({
                    **stats,
                    "score": (
                        stats["correct"] * MARKS_CORRECT
                        + stats["incorrect"] * MARKS_INCORRECT
                    ),
                    "maxScore": stats["total"] * MARKS_CORRECT,
                    "accuracy": _accuracy(stats["correct"], stats["total"]),
                })
            weak_topics = sorted(
                (t for t in per_topic.values()
                 if t["incorrect"] + t["unattempted"] > 0),
                key=lambda t: (-(t["incorrect"] + t["unattempted"]),
                               t["subject"], t["topic"]),
            )
            submitted_at = int(time.time())
            result = {
                "success": True,
                "diagnostic": True,
                "coinsAwarded": 0,
                "attemptId": request.attemptId,
                "alreadySubmitted": False,
                "total": total,
                "correct": correct,
                "incorrect": incorrect,
                "unattempted": unattempted,
                "score": score,
                "maxScore": total * MARKS_CORRECT,
                "accuracy": _accuracy(correct, total),
                "subjectBreakdown": breakdown,
                "weakTopics": weak_topics,
                "results": results,
                "submittedAtEpoch": submitted_at,
            }
            # Single source of truth: the submitted attempt doc.
            # History is derived from attempts on read; no duplicate
            # summary copy is written onto the user doc any more.
            transaction.set(
                attempt_ref,
                {"status": "submitted",
                 "submittedAtEpoch": submitted_at,
                 "result": result,
                 # Terminal (DB-02): submitted attempt is
                 # history, never TTL-deleted.
                 "expiresAt": firestore.DELETE_FIELD,
                 "cleanupExpiresAt": None},
                merge=True,
            )
            return result

        return _run_transaction(db, work)
    except HTTPException:
        raise
    except Exception:
        logger.exception("assessment submit failed")
        raise HTTPException(
            status_code=500,
            detail="Could not submit the assessment. Please try again later.",
        )


@router.get("/assessment/history")
def assessment_history(
    current_user: dict = Depends(enforce_read_rate_limit),
):
    """Own latest assessment summary + capped history, newest first.

    Derived from submitted ``assessmentAttempts`` (the one source of
    truth); legacy user-doc copies only fill gaps for attempts that
    predate derivation, deduped by attemptId.
    """
    uid = current_user["uid"]
    try:
        db = firestore.client()
        summaries = []
        seen = set()
        query = (
            db.collection("assessmentAttempts")
            .where("uid", "==", uid)
            .where("status", "==", "submitted")
            .order_by("submittedAtEpoch", direction=firestore.Query.DESCENDING)
            .limit(HISTORY_LIMIT)
        )
        for doc in query.stream():
            data = doc.to_dict() or {}
            result = data.get("result")
            if not isinstance(result, dict):
                continue
            attempt_id = result.get("attemptId") or doc.id
            if attempt_id in seen:
                continue
            seen.add(attempt_id)
            summaries.append({
                "attemptId": attempt_id,
                "submittedAtEpoch": result.get(
                    "submittedAtEpoch", data.get("submittedAtEpoch")),
                "total": result.get("total"),
                "correct": result.get("correct"),
                "incorrect": result.get("incorrect"),
                "unattempted": result.get("unattempted"),
                "score": result.get("score"),
                "maxScore": result.get("maxScore"),
                "accuracy": result.get("accuracy"),
                "subjectBreakdown": result.get("subjectBreakdown"),
            })
        if len(summaries) < HISTORY_LIMIT:
            user_doc = db.collection("users").document(uid).get(
                field_paths=["assessmentHistory", "lastAssessment"])
            data = (user_doc.to_dict() or {}) if user_doc.exists else {}
            legacy = data.get("assessmentHistory")
            legacy = legacy if isinstance(legacy, list) else []
            last = data.get("lastAssessment")
            if isinstance(last, dict):
                legacy = [last] + legacy
            for entry in legacy:
                if not isinstance(entry, dict):
                    continue
                attempt_id = entry.get("attemptId")
                if attempt_id in seen:
                    continue
                seen.add(attempt_id)
                summaries.append(entry)
            summaries.sort(
                key=lambda h: h.get("submittedAtEpoch") or 0,
                reverse=True,
            )
            summaries = summaries[:HISTORY_LIMIT]
        return {
            "success": True,
            "lastAssessment": summaries[0] if summaries else None,
            "assessmentHistory": summaries,
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("assessment history failed")
        raise HTTPException(
            status_code=500,
            detail="Could not load assessment history. Please try again later.",
        )
