"""Per-user active quizSessions cap (DB-20).

Every database-quiz/bank call creates a session doc carrying the
full question set. Without a cap, abandoned in-progress sessions
accumulate until TTL cleanup (an owner console step) removes them.

Policy: at most ``MAX_ACTIVE_QUIZ_SESSIONS`` unexpired in-progress
sessions per user. Creating one more expires the oldest active
session(s) first (status ``expired``, cleanup timestamp set to now
so TTL can collect it) instead of rejecting the student -- someone
who abandoned five quizzes must not be locked out for two hours.
Submitted sessions are history and are never touched.

Best-effort by design: if the cap query fails (e.g. the composite
index in firestore.indexes.json is not deployed/enabled yet), the
failure is logged and session creation proceeds -- a storage-hygiene
cap must never break starting a quiz. Concurrent creates can
overshoot by the concurrency width; the next create trims back.
"""

import logging
import time
from datetime import datetime, timezone

from firebase_admin import firestore

logger = logging.getLogger(__name__)

MAX_ACTIVE_QUIZ_SESSIONS = 5
# Scan bound: far above the cap, so a pre-cap backlog is trimmed
# over a few creates instead of one unbounded read.
_SCAN_LIMIT = 50


def enforce_quiz_session_cap(client, uid: str, now: int = None) -> int:
    """Expire oldest active sessions so a new one fits the cap.

    Returns how many sessions were expired. Never raises.
    """
    if now is None:
        now = int(time.time())
    try:
        docs = list(
            client.collection("quizSessions")
            .where("uid", "==", uid)
            .where("status", "==", "in_progress")
            .order_by("createdAtEpoch")
            .select(["status", "createdAtEpoch", "expiresAtEpoch"])
            .limit(_SCAN_LIMIT)
            .stream()
        )
    except Exception:
        logger.exception(
            "quiz session cap check failed; allowing session creation"
        )
        return 0
    active = []
    for doc in docs:  # oldest first (createdAtEpoch ascending)
        data = doc.to_dict() or {}
        expires = data.get("expiresAtEpoch")
        if isinstance(expires, (int, float)) and expires <= now:
            continue  # already expired by the clock; submit 410s it
        active.append(doc.id)
    # Room for the session about to be created.
    excess = len(active) - (MAX_ACTIVE_QUIZ_SESSIONS - 1)
    if excess <= 0:
        return 0
    expired = 0
    cleanup_at = datetime.fromtimestamp(now, timezone.utc)
    for session_id in active[:excess]:
        try:
            client.collection("quizSessions").document(
                session_id
            ).set(
                {
                    "status": "expired",
                    "expiresAtEpoch": now,
                    "expiresAt": firestore.DELETE_FIELD,
                    "cleanupExpiresAt": cleanup_at,
                },
                merge=True,
            )
            expired += 1
        except Exception:
            logger.exception(
                "quiz session cap: expiring oldest session failed"
            )
    if expired:
        logger.info(
            "quiz session cap: expired %d oldest session(s) for user",
            expired,
        )
    return expired
