"""Real analytics aggregates from Firestore data the frontend actually writes.

Data sources (verified against the frontend, 2026-12-23):

- ``quizResults`` (written server-side by quiz-submit since the
  final sweep; older rows were client-written by quiz.js): one document per completed quiz with
  ``userId``, ``quizTitle``, ``totalQuestions``, ``correctAnswers``,
  ``accuracy``, ``timeSpent``, ``completedAt`` (server timestamp),
  ``subject``, ``difficulty`` and ``questions`` — a list of
  ``{question, userAnswer, correctAnswer, isCorrect, options,
  explanation, hint, subject, topic, timeSpentSeconds}``.
- ``userProgress`` topic aggregates (written server-side by
  quiz-submit / ``POST /questions/record-progress``): one document
  per ``{uid}_{subject}_{topic}`` with ``userId``, ``kind``
  (``"topic_aggregate"`` on new writes), ``subject``, ``topic``,
  ``totalAttempts``, ``correctAttempts``, ``lastUpdated``. The
  same collection also holds client-written per-question revision
  docs (``{uid}_revision_{questionId}``, ``kind="revision"``);
  those are a different entity and are never counted as topic
  aggregates (DB-05).

``quizResults`` is the primary source. ``userProgress`` is only used as a
fallback when a user has no quiz results yet (e.g. only per-question
progress was recorded) — the two are never summed together, because the
frontend writes both for the same quiz and that would double-count.

Nothing here invents data: when there is no data, aggregates say so
(``has_data: False`` and ``accuracy: None``) instead of reporting a
hardcoded zero as if it were a measured result. There is deliberately
no score/rank "prediction" — no trained model exists in this codebase,
so the ML endpoints report descriptive statistics only.

This module replaces the old unwired ``progress_calculator`` /
``ml_service`` / ``firebase_service`` modules, which required
numpy/scikit-learn (not in requirements), created a Firestore client at
import time, and returned fabricated predictions.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

# Students are in India: day boundaries (weekly chart, consistency)
# use Asia/Kolkata, not UTC (sweep M13/M14 -- UTC reset at 05:30 IST
# split one study evening across two "days").
IST = ZoneInfo("Asia/Kolkata")
MAX_LABELS = 50  # distinct subject/topic labels kept; rest -> Other

logger = logging.getLogger(__name__)

# Hard caps (P3): analytics must not stream an unbounded collection or
# build unbounded response maps from client-written documents.
MAX_DOCS_PER_COLLECTION = 1000
MAX_QUESTIONS_PER_DOC = 500
MAX_COUNTER = 1_000_000
MAX_LABEL_CHARS = 100

SUBJECTS = ("Physics", "Chemistry", "Maths")
NO_DATA_MESSAGE = (
    "No quiz data yet. Complete a quiz to see your progress here."
)


class AnalyticsUnavailable(Exception):
    """Firestore could not be reached; endpoints turn this into a 503."""


def _get_db():
    try:
        from firebase_admin import firestore

        return firestore.client()
    except Exception as exc:  # pragma: no cover - exercised via mocks
        logger.error("Firestore unavailable for analytics: %s", exc)
        raise AnalyticsUnavailable(str(exc)) from exc


def _is_topic_aggregate(row: dict[str, Any]) -> bool:
    """True for userProgress topic aggregates, False for revision.

    Dual-shape reader (DB-05): new aggregate writes carry
    kind="topic_aggregate" and revision writes kind="revision";
    legacy docs have no kind and are recognised by shape --
    revision docs carry questionId/revisedCount and the
    ``_revision_`` doc-id infix. Revision markers win over a
    (client-forgeable) kind value.
    """
    if row.get("questionId") or "revisedCount" in row:
        return False
    if "_revision_" in str(row.get("id") or ""):
        return False
    kind = row.get("kind")
    if kind is not None:
        return kind == "topic_aggregate"
    return True


def _fetch_collection(db, name: str, uid: str) -> list[dict[str, Any]]:
    try:
        query = db.collection(name).where("userId", "==", uid)
        if name == "quizResults":
            # Recency order before the cap (M14): without order_by
            # the 1000-doc cap kept an arbitrary subset and trends
            # were computed from stale data. Index (userId,
            # completedAt DESC) is declared in firestore.indexes.
            from firebase_admin import firestore as _fs

            query = query.order_by(
                "completedAt", direction=_fs.Query.DESCENDING
            )
        docs = query.limit(MAX_DOCS_PER_COLLECTION).stream()
        rows = []
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("id", doc.id)
            rows.append(data)
        return rows
    except AnalyticsUnavailable:
        raise
    except Exception as exc:
        logger.error("Failed reading %s for analytics: %s", name, exc)
        raise AnalyticsUnavailable(str(exc)) from exc


def _fetch_topic_progress(db, uid: str) -> list[dict[str, Any]]:
    """Topic aggregates only, separate from revision docs (DB-05).

    Two bounded queries merged by doc id: kind="topic_aggregate"
    (index userId+kind; new writes) and the legacy userId scan
    filtered by shape (pre-kind aggregates). Revision docs can no
    longer push aggregates out of one shared arbitrary cap, and
    legacy aggregates keep counting until rewritten with kind.
    """
    try:
        rows_by_id: dict[str, dict[str, Any]] = {}
        queries = (
            db.collection("userProgress")
            .where("userId", "==", uid)
            .where("kind", "==", "topic_aggregate"),
            db.collection("userProgress").where("userId", "==", uid),
        )
        for query in queries:
            docs = (
                query.select([
                    "userId", "kind", "subject", "topic",
                    "totalAttempts", "correctAttempts",
                    "questionId", "revisedCount",
                ])
                .limit(MAX_DOCS_PER_COLLECTION)
                .stream()
            )
            for doc in docs:
                data = doc.to_dict() or {}
                data.setdefault("id", doc.id)
                if _is_topic_aggregate(data):
                    rows_by_id[doc.id] = data
        return list(rows_by_id.values())
    except Exception as exc:
        logger.error("Failed reading userProgress for analytics: %s", exc)
        raise AnalyticsUnavailable(str(exc)) from exc


def fetch_user_data(uid: str, db=None) -> dict[str, Any]:
    """Return the raw rows analytics are computed from for ``uid``."""
    db = db if db is not None else _get_db()
    quiz_results = _fetch_collection(db, "quizResults", uid)
    # Only pay for the fallback read when there are no quiz results.
    user_progress = (
        [] if quiz_results else _fetch_topic_progress(db, uid)
    )
    return {"quiz_results": quiz_results, "user_progress": user_progress}


# ---------------------------------------------------------------- helpers

def _as_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and value != value:  # NaN
        return 0
    try:
        return max(0, min(MAX_COUNTER, int(value)))
    except (OverflowError, ValueError):
        return 0


def _label(value: Any, fallback: str) -> str:
    text = str(value or fallback).strip()
    return (text or fallback)[:MAX_LABEL_CHARS]


def _accuracy(correct: int, total: int) -> Optional[float]:
    if total <= 0:
        return None
    return round(correct / total * 100, 1)


def _parse_date(value: Any) -> Optional[date]:
    """Best-effort date from a Firestore timestamp / datetime / ISO string."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(IST).date()
        return value.date()
    if isinstance(value, date):
        return value
    # Firestore Timestamp-like objects expose to_datetime() in some SDKs.
    to_datetime = getattr(value, "to_datetime", None)
    if callable(to_datetime):
        try:
            return to_datetime().date()
        except Exception:
            return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=IST).date()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return parsed.astimezone(IST).date()
            return parsed.date()
        except ValueError:
            return None
    return None


def _quiz_totals(result: dict[str, Any]) -> tuple[int, int]:
    """(total, correct) for one quizResults doc.

    Prefer the stored counters; fall back to the embedded questions list
    for older/partial documents.
    """
    total = _as_int(result.get("totalQuestions"))
    correct = _as_int(result.get("correctAnswers"))
    questions = result.get("questions")
    if total <= 0 and isinstance(questions, list):
        capped = questions[:MAX_QUESTIONS_PER_DOC]
        total = len(capped)
        correct = sum(
            1 for q in capped if isinstance(q, dict) and q.get("isCorrect")
        )
    # Guard against corrupt counters.
    correct = max(0, min(correct, total)) if total > 0 else 0
    return total, correct


def _subject_topic_stats(
    quiz_results: list[dict[str, Any]],
    user_progress: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, dict[str, int]]]]:
    """Per-subject and per-(subject, topic) attempt counts.

    From the embedded per-question rows of quizResults when available,
    otherwise from userProgress documents. Subjects outside the three
    JEE subjects (e.g. the frontend's "General" default) are kept under
    their own name rather than silently remapped.
    """
    subjects: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "correct": 0}
    )
    topics: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: defaultdict(lambda: {"total": 0, "correct": 0})
    )

    if quiz_results:
        for result in quiz_results:
            questions = result.get("questions")
            if isinstance(questions, list) and questions:
                for q in questions[:MAX_QUESTIONS_PER_DOC]:
                    if not isinstance(q, dict):
                        continue
                    subject = _label(
                        q.get("subject") or result.get("subject"), "General"
                    )
                    topic = _label(q.get("topic"), "Unknown")
                    subjects[subject]["total"] += 1
                    topics[subject][topic]["total"] += 1
                    if q.get("isCorrect"):
                        subjects[subject]["correct"] += 1
                        topics[subject][topic]["correct"] += 1
            else:
                # No per-question rows: attribute the quiz totals to the
                # quiz-level subject, with no topic breakdown invented.
                total, correct = _quiz_totals(result)
                subject = _label(result.get("subject"), "General")
                subjects[subject]["total"] += total
                subjects[subject]["correct"] += correct
    else:
        for row in user_progress:
            subject = _label(row.get("subject"), "General")
            topic = _label(row.get("topic"), "Unknown")
            total = _as_int(row.get("totalAttempts"))
            correct = max(0, min(_as_int(row.get("correctAttempts")), total))
            subjects[subject]["total"] += total
            subjects[subject]["correct"] += correct
            topics[subject][topic]["total"] += total
            topics[subject][topic]["correct"] += correct

    # Cap distinct labels (M14): client-written docs could mint
    # unbounded subject/topic keys and bloat every response. Keep
    # the busiest MAX_LABELS topics per subject, fold the rest
    # into "Other".
    capped_topics: dict[str, dict[str, dict[str, int]]] = {}
    for subject, topic_stats in topics.items():
        if len(topic_stats) <= MAX_LABELS:
            capped_topics[subject] = dict(topic_stats)
            continue
        ranked = sorted(
            topic_stats.items(), key=lambda kv: -kv[1]["total"]
        )
        kept = dict(ranked[:MAX_LABELS])
        other = {"total": 0, "correct": 0}
        for _topic, stats in ranked[MAX_LABELS:]:
            other["total"] += stats["total"]
            other["correct"] += stats["correct"]
        kept["Other"] = other
        capped_topics[subject] = kept
    return dict(subjects), capped_topics


def _level(accuracy: Optional[float], questions_attempted: int) -> str:
    if accuracy is None or questions_attempted == 0:
        return "No data yet"
    if questions_attempted < 20:
        return "Beginner"
    if accuracy >= 80:
        return "Advanced"
    if accuracy >= 60:
        return "Intermediate"
    if accuracy >= 40:
        return "Developing"
    return "Beginner"


# ---------------------------------------------------------------- aggregates

def overall(data: dict[str, Any]) -> dict[str, Any]:
    quiz_results = data["quiz_results"]
    user_progress = data["user_progress"]

    if quiz_results:
        total = correct = 0
        for result in quiz_results:
            t, c = _quiz_totals(result)
            total += t
            correct += c
        total_quizzes: Optional[int] = len(quiz_results)
        source = "quizResults"
    elif user_progress:
        total = sum(_as_int(r.get("totalAttempts")) for r in user_progress)
        correct = sum(
            max(0, min(_as_int(r.get("correctAttempts")),
                       _as_int(r.get("totalAttempts"))))
            for r in user_progress
        )
        # Stable schema (M14): always an int. Per-question records
        # are not whole quizzes, so the honest count is 0.
        total_quizzes = 0
        source = "userProgress"
    else:
        return {
            "has_data": False,
            "message": NO_DATA_MESSAGE,
            "source": None,
            "total_quizzes": 0,
            "total_score": 0,
            "correct_answers": 0,
            "questions_attempted": 0,
            "accuracy": None,
            "level": "No data yet",
        }

    accuracy = _accuracy(correct, total)
    return {
        "has_data": total > 0,
        "message": None if total > 0 else NO_DATA_MESSAGE,
        "source": source,
        "total_quizzes": total_quizzes,
        # Kept for response compatibility: correct answers, as before
        # this field existed but was always a hardcoded 0.
        "total_score": correct,
        "correct_answers": correct,
        "questions_attempted": total,
        "accuracy": accuracy,
        "level": _level(accuracy, total),
    }


def weekly(data: dict[str, Any], today: Optional[date] = None) -> dict[str, Any]:
    """Last 7 days (oldest first) from quizResults completion dates."""
    quiz_results = data["quiz_results"]
    if not quiz_results:
        # userProgress has no per-day history, so there is no honest
        # weekly series to report from it.
        return {"has_data": False, "message": NO_DATA_MESSAGE, "days": []}

    today = today or datetime.now(IST).date()
    per_day: dict[date, dict[str, int]] = defaultdict(
        lambda: {"questions": 0, "correct": 0, "quizzes": 0}
    )
    for result in quiz_results:
        day = _parse_date(result.get("completedAt"))
        if day is None:
            continue
        total, correct = _quiz_totals(result)
        per_day[day]["questions"] += total
        per_day[day]["correct"] += correct
        per_day[day]["quizzes"] += 1

    days = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        stats = per_day.get(day, {"questions": 0, "correct": 0, "quizzes": 0})
        days.append(
            {
                "date": day.isoformat(),
                "day": day.strftime("%a"),
                "quizzes": stats["quizzes"],
                "questions": stats["questions"],
                "correct": stats["correct"],
                "accuracy": _accuracy(stats["correct"], stats["questions"]),
            }
        )
    in_window = any(d["quizzes"] > 0 for d in days)
    return {
        "has_data": in_window,
        "message": None if in_window else NO_DATA_MESSAGE,
        "days": days,
    }


def subject_progress(data: dict[str, Any]) -> dict[str, Any]:
    subjects, _ = _subject_topic_stats(data["quiz_results"], data["user_progress"])
    detail: dict[str, Any] = {}
    for subject in SUBJECTS:
        stats = subjects.get(subject, {"total": 0, "correct": 0})
        detail[subject] = {
            "total": stats["total"],
            "correct": stats["correct"],
            "accuracy": _accuracy(stats["correct"], stats["total"]),
        }
    # Keep any non-standard subject the data actually contains visible.
    for subject, stats in subjects.items():
        if subject not in detail:
            detail[subject] = {
                "total": stats["total"],
                "correct": stats["correct"],
                "accuracy": _accuracy(stats["correct"], stats["total"]),
            }
    has_data = any(s["total"] > 0 for s in detail.values())
    return {
        "has_data": has_data,
        "message": None if has_data else NO_DATA_MESSAGE,
        "subjects": detail,
    }


def topic_heatmap(data: dict[str, Any]) -> dict[str, Any]:
    _, topics = _subject_topic_stats(data["quiz_results"], data["user_progress"])
    heatmap: dict[str, Any] = {}
    for subject, topic_stats in topics.items():
        heatmap[subject] = {
            topic: {
                "total": stats["total"],
                "correct": stats["correct"],
                "accuracy": _accuracy(stats["correct"], stats["total"]),
            }
            for topic, stats in sorted(topic_stats.items())
            if stats["total"] > 0
        }
    has_data = any(heatmap.values())
    return {
        "has_data": has_data,
        "message": None if has_data else NO_DATA_MESSAGE,
        "topics": heatmap,
    }


def _weak_areas(data: dict[str, Any], min_attempts: int = 2,
                threshold: float = 60.0) -> list[dict[str, Any]]:
    """Topics with enough attempts and accuracy below ``threshold``."""
    _, topics = _subject_topic_stats(data["quiz_results"], data["user_progress"])
    weak = []
    for subject, topic_stats in topics.items():
        for topic, stats in topic_stats.items():
            accuracy = _accuracy(stats["correct"], stats["total"])
            if (
                stats["total"] >= min_attempts
                and accuracy is not None
                and accuracy < threshold
            ):
                weak.append(
                    {
                        "subject": subject,
                        "topic": topic,
                        "total": stats["total"],
                        "correct": stats["correct"],
                        "accuracy": accuracy,
                    }
                )
    weak.sort(key=lambda w: (w["accuracy"], -w["total"]))
    return weak


def _recent_trend(quiz_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Accuracy of the most recent half of quizzes vs the earlier half."""
    dated = []
    for result in quiz_results:
        day = _parse_date(result.get("completedAt"))
        total, correct = _quiz_totals(result)
        if day is not None and total > 0:
            dated.append((day, total, correct))
    if len(dated) < 2:
        return {"pattern": "insufficient_data", "recent_accuracy": None,
                "earlier_accuracy": None}
    dated.sort(key=lambda row: row[0])
    mid = len(dated) // 2
    earlier, recent = dated[:mid], dated[mid:]

    def acc(rows):
        return _accuracy(sum(r[2] for r in rows), sum(r[1] for r in rows))

    earlier_acc, recent_acc = acc(earlier), acc(recent)
    if earlier_acc is None or recent_acc is None:
        pattern = "insufficient_data"
    elif recent_acc > earlier_acc + 5:
        pattern = "improving"
    elif recent_acc < earlier_acc - 5:
        pattern = "declining"
    else:
        pattern = "stable"
    return {"pattern": pattern, "recent_accuracy": recent_acc,
            "earlier_accuracy": earlier_acc}


def performance_analysis(data: dict[str, Any],
                         today: Optional[date] = None) -> dict[str, Any]:
    """Descriptive performance summary. No fabricated ML prediction."""
    summary = overall(data)
    if not summary["has_data"]:
        return {
            "has_data": False,
            "message": NO_DATA_MESSAGE,
            "performance_metrics": {
                "predicted_score": None,
                "current_level": "Insufficient Data",
                "improvement_potential": None,
                "consistency_score": None,
                "accuracy": None,
                "total_quizzes": 0,
                "questions_attempted": 0,
            },
            "weak_areas": [],
            "learning_insights": {
                "pattern": "insufficient_data",
                "suggestion": "Complete more quizzes to get insights",
            },
            "rank_prediction": {
                "predicted_rank_range": None,
                "confidence": "none",
                "note": "Rank prediction is not available; no trained "
                        "model exists for it.",
            },
            "recommendations": [],
        }

    weak = _weak_areas(data)
    trend = _recent_trend(data["quiz_results"])

    # Consistency: share of the last 7 days with at least one quiz.
    today = today or datetime.now(IST).date()
    active_days = {
        day
        for day in (_parse_date(r.get("completedAt"))
                    for r in data["quiz_results"])
        if day is not None and today - timedelta(days=6) <= day <= today
    }
    consistency = (
        round(len(active_days) / 7 * 100, 1) if data["quiz_results"] else None
    )

    recommendations = [
        f"Revise {w['topic']} ({w['subject']}): "
        f"{w['accuracy']}% accuracy over {w['total']} attempts."
        for w in weak[:5]
    ]
    if trend["pattern"] == "declining":
        recommendations.append(
            "Your recent accuracy is lower than before; revisit recent "
            "mistakes before attempting new topics."
        )

    return {
        "has_data": True,
        "message": None,
        "performance_metrics": {
            # No trained model exists, so no score is predicted.
            "predicted_score": None,
            "current_level": summary["level"],
            "improvement_potential": None,
            "consistency_score": consistency,
            "accuracy": summary["accuracy"],
            "total_quizzes": summary["total_quizzes"],
            "questions_attempted": summary["questions_attempted"],
        },
        "weak_areas": weak,
        "learning_insights": {
            "pattern": trend["pattern"],
            "recent_accuracy": trend["recent_accuracy"],
            "earlier_accuracy": trend["earlier_accuracy"],
            "suggestion": (
                "Focus on your weakest topics first."
                if weak else
                "No weak topic stands out yet; keep practising across "
                "subjects."
            ),
        },
        "rank_prediction": {
            "predicted_rank_range": None,
            "confidence": "none",
            "note": "Rank prediction is not available; no trained "
                    "model exists for it.",
        },
        "recommendations": recommendations,
    }


def recommendations(data: dict[str, Any]) -> dict[str, Any]:
    analysis = performance_analysis(data)
    return {
        "has_data": analysis["has_data"],
        "message": analysis["message"],
        "recommendations": analysis["recommendations"],
        "weak_areas": analysis["weak_areas"],
    }
